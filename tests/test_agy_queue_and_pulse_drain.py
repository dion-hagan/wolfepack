#!/usr/bin/env python3
"""Hermetic tests for wp-06a.11: turn-idle agy ghosts must not strand queues or drains.

Covers:
1. ``server._harness_turn_progress`` / ``server._agy_transcript_turn_done`` /
   ``server._harness_turn_idle``: turn-end evidence (a result event, an assistant
   text block, or a final-shaped PLANNER_RESPONSE in the brain transcript) plus a
   quiet window marks a lingering agy_cli run turn-idle, while an active turn or
   missing evidence stays busy.
2. ``server._is_session_busy``: the /reply and Send Now gates exempt the ghost
   (registry, fast path and disk path) but keep a genuinely active turn busy.
3. ``server._is_session_active_for_restart`` and
   ``restart_drain.collect_active_runs_snapshot``: the Pulse graceful-restart
   drain reaches zero when every live run is turn-idle.
4. ``server._enrich_harness_entry``: the enriched entry carries an orthogonal
   ``turn_idle`` flag next to the reconciled status.
5. ``session_ops.clear_session``: the /clear escape hatch works on a ghost
   (in-place reset) and still refuses an active turn with session_busy.
6. ``index.html``: Send Now, the composer and the queue auto-flush honor
   ``turn_idle``, and the inline JS still parses under node --check.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()
import antigravity_store as _agy_store  # noqa: E402
import restart_drain as _restart_drain  # noqa: E402
import server as _server  # noqa: E402
import session_ops as _session_ops  # noqa: E402

CONV_ID = "22222222-3333-4444-5555-666666666666"
QUIET_S = _server._AGY_TURN_IDLE_QUIET_S
INDEX_HTML = WOLFEDEN_DIR / "index.html"
HUMAN = {"kind": "human", "authenticated": True, "thread_id": "", "tier": "human", "project_id": ""}


class _FakeWarmPool:
    def __init__(self, entries=None):
        self._entries = dict(entries or {})

    def info(self, sid):
        return self._entries.get(sid)

    def is_busy(self, sid):
        entry = self._entries.get(sid)
        return bool(entry and entry.get("busy"))

    def stop(self, sid):
        return None


class _EmptyBgTasks:
    def active_oneshot_ids(self):
        return []

    def get_task(self, tid, **_kwargs):
        return {}


_RUN_SEQ = [0]


def _next_run_id(prefix="agyq"):
    _RUN_SEQ[0] += 1
    return "%s%d%d" % (prefix, os.getpid() % 97, _RUN_SEQ[0])


def _iso_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _ev_opener():
    return {"type": "harness_user", "message": {"content": "watch the alerts"}}


def _ev_thinking():
    return {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "checking"}]}}


def _ev_text(text="turn answer ready"):
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}


def _ev_result():
    return {"type": "result", "subtype": "success", "is_error": False}


def _tr_user_input(text="please start the watch"):
    return {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": text}


def _tr_planner_final(text="watch registered"):
    return {"type": "PLANNER_RESPONSE", "content": text, "tool_calls": []}


def _tr_planner_tool(text="running the check now"):
    return {"type": "PLANNER_RESPONSE", "content": text, "tool_calls": [{"name": "Bash", "input": {}}]}


def _write_run(run_id, events, meta_extra=None, backdate_s=0.0):
    """Write one hermetic agy_cli run (meta + events) under the sandbox RUNS_DIR."""
    runs_dir = pathlib.Path(_server.RUNS_DIR)
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "run_id": run_id,
        "transport": "agy_cli",
        "status": "running",
        "pid": os.getpid(),
        "started_at": _iso_now(),
        "updated_at": _iso_now(),
        "finished_at": None,
        "exit_code": None,
    }
    if meta_extra:
        meta.update(meta_extra)
    meta_path = runs_dir / (run_id + ".meta.json")
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    events_path = runs_dir / (run_id + ".events.jsonl")
    events_path.write_text("".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8")
    if backdate_s:
        stamp = time.time() - backdate_s
        os.utime(meta_path, (stamp, stamp))
        os.utime(events_path, (stamp, stamp))
    return meta_path, events_path


def _write_transcript(conv_id, events, backdate_s=0.0):
    """Write a brain transcript the way the agy CLI does, under the sandbox brain dir."""
    root = pathlib.Path(_agy_store.ANTIGRAVITY_CLI_BRAIN_DIR) / conv_id / ".system_generated" / "logs"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "transcript.jsonl"
    path.write_text("".join(json.dumps(ev) + "\n" for ev in events), encoding="utf-8")
    if backdate_s:
        stamp = time.time() - backdate_s
        os.utime(path, (stamp, stamp))
    return path


def _read_meta(meta_path):
    return json.loads(meta_path.read_text(encoding="utf-8"))


class _GhostBase(unittest.TestCase):
    def setUp(self):
        self._stack = []
        self._patch(_server, "_WARM_POOL", _FakeWarmPool({}))
        self._patch(_server, "_get_bg_tasks", lambda: _EmptyBgTasks())

    def tearDown(self):
        for p in reversed(self._stack):
            p.stop()

    def _patch(self, target, attr, value):
        p = mock.patch.object(target, attr, value)
        p.start()
        self._stack.append(p)
        return p


class TestTurnIdleDetection(_GhostBase):
    def test_text_evidence_after_opener_is_turn_end(self):
        run_id = _next_run_id()
        meta_path, events_path = _write_run(
            run_id, [_ev_opener(), _ev_thinking(), _ev_text()], backdate_s=QUIET_S + 30.0
        )
        raw = _read_meta(meta_path)
        sid = "harness:" + run_id
        self.assertTrue(_server._harness_turn_idle(raw, events_path, canonical_id=sid))

    def test_result_event_after_opener_is_turn_end(self):
        run_id = _next_run_id()
        meta_path, events_path = _write_run(
            run_id, [_ev_opener(), _ev_result()], backdate_s=QUIET_S + 30.0
        )
        raw = _read_meta(meta_path)
        sid = "harness:" + run_id
        self.assertTrue(_server._harness_turn_idle(raw, events_path, canonical_id=sid))

    def test_thinking_only_active_turn_stays_busy(self):
        run_id = _next_run_id()
        meta_path, events_path = _write_run(run_id, [_ev_opener(), _ev_thinking()])
        raw = _read_meta(meta_path)
        sid = "harness:" + run_id
        self.assertFalse(_server._harness_turn_idle(raw, events_path, canonical_id=sid))

    def test_fresh_text_evidence_inside_quiet_window_stays_busy(self):
        run_id = _next_run_id()
        meta_path, events_path = _write_run(run_id, [_ev_opener(), _ev_text()])
        raw = _read_meta(meta_path)
        sid = "harness:" + run_id
        self.assertFalse(_server._harness_turn_idle(raw, events_path, canonical_id=sid))

    def test_result_then_new_opener_is_active_again(self):
        run_id = _next_run_id()
        meta_path, events_path = _write_run(
            run_id,
            [_ev_opener(), _ev_result(), _ev_opener(), _ev_thinking()],
            backdate_s=QUIET_S + 30.0,
        )
        raw = _read_meta(meta_path)
        sid = "harness:" + run_id
        self.assertFalse(_server._harness_turn_idle(raw, events_path, canonical_id=sid))

    def test_transport_status_and_terminal_meta_guards(self):
        run_id = _next_run_id()
        meta_path, events_path = _write_run(
            run_id, [_ev_opener(), _ev_text()], backdate_s=QUIET_S + 30.0
        )
        raw = _read_meta(meta_path)
        sid = "harness:" + run_id
        self.assertTrue(_server._harness_turn_idle(raw, events_path, canonical_id=sid))
        self.assertFalse(
            _server._harness_turn_idle(dict(raw, transport="claude"), events_path, canonical_id=sid)
        )
        self.assertFalse(
            _server._harness_turn_idle(dict(raw, status="done"), events_path, canonical_id=sid)
        )
        self.assertFalse(
            _server._harness_turn_idle(dict(raw, finished_at=_iso_now()), events_path, canonical_id=sid)
        )
        self.assertFalse(
            _server._harness_turn_idle(dict(raw, exit_code=0), events_path, canonical_id=sid)
        )

    def test_transcript_final_response_marks_idle_when_events_silent(self):
        run_id = _next_run_id()
        # The pump thread died (a restart), so nothing more is ever written to the
        # events tail; only the transcript shows the planner finished its response.
        meta_path, events_path = _write_run(
            run_id,
            [_ev_opener()],
            meta_extra={"agy_conversation_id": CONV_ID},
            backdate_s=QUIET_S + 30.0,
        )
        _write_transcript(CONV_ID, [_tr_user_input(), _tr_planner_final()], backdate_s=QUIET_S + 30.0)
        raw = _read_meta(meta_path)
        sid = "harness:" + run_id
        self.assertTrue(_server._harness_turn_idle(raw, events_path, canonical_id=sid))

    def test_transcript_mid_turn_tool_call_is_not_final(self):
        run_id = _next_run_id()
        meta_path, events_path = _write_run(
            run_id,
            [_ev_opener()],
            meta_extra={"agy_conversation_id": CONV_ID},
            backdate_s=QUIET_S + 30.0,
        )
        _write_transcript(CONV_ID, [_tr_user_input(), _tr_planner_tool()], backdate_s=QUIET_S + 30.0)
        raw = _read_meta(meta_path)
        sid = "harness:" + run_id
        self.assertFalse(_server._harness_turn_idle(raw, events_path, canonical_id=sid))

    def test_transcript_non_explicit_user_input_does_not_open_turn(self):
        run_id = _next_run_id()
        meta_path, events_path = _write_run(
            run_id,
            [_ev_opener()],
            meta_extra={"agy_conversation_id": CONV_ID},
            backdate_s=QUIET_S + 30.0,
        )
        _write_transcript(
            CONV_ID,
            [{"type": "USER_INPUT", "source": "SCHEDULER", "content": "tick"}, _tr_planner_final()],
            backdate_s=QUIET_S + 30.0,
        )
        raw = _read_meta(meta_path)
        sid = "harness:" + run_id
        self.assertFalse(_server._harness_turn_idle(raw, events_path, canonical_id=sid))

    def test_missing_conversation_id_yields_none(self):
        raw = {"transport": "agy_cli", "status": "running"}
        self.assertIsNone(_server._agy_transcript_turn_done(raw))


class TestBusyGate(_GhostBase):
    def test_text_evidence_ghost_is_not_busy(self):
        run_id = _next_run_id()
        sid = "harness:" + run_id
        _write_run(run_id, [_ev_opener(), _ev_thinking(), _ev_text()], backdate_s=QUIET_S + 30.0)
        self.assertTrue(_server._harness_sid_turn_idle(sid))
        self.assertFalse(_server._is_session_busy(sid))

    def test_result_evidence_ghost_is_not_busy(self):
        run_id = _next_run_id()
        sid = "harness:" + run_id
        _write_run(run_id, [_ev_opener(), _ev_result()], backdate_s=QUIET_S + 30.0)
        self.assertFalse(_server._is_session_busy(sid))

    def test_active_turn_stays_busy(self):
        run_id = _next_run_id()
        sid = "harness:" + run_id
        _write_run(run_id, [_ev_opener(), _ev_thinking()])
        self.assertTrue(_server._is_session_busy(sid))

    def test_registry_ghost_is_exempt_but_registry_active_is_not(self):
        ghost_run = _next_run_id()
        active_run = _next_run_id()
        ghost_sid = "harness:" + ghost_run
        active_sid = "harness:" + active_run
        _write_run(ghost_run, [_ev_opener(), _ev_text()], backdate_s=QUIET_S + 30.0)
        _write_run(active_run, [_ev_opener(), _ev_thinking()])
        reg = _server._ACTIVE_PROVIDER_RUNS
        reg.add(ghost_sid)
        reg.add(active_sid)
        try:
            self.assertFalse(_server._is_session_busy(ghost_sid))
            self.assertTrue(_server._is_session_busy(active_sid))
        finally:
            reg.discard(ghost_sid)
            reg.discard(active_sid)

    def test_fast_path_honors_enriched_turn_idle(self):
        run_id = _next_run_id()
        sid = "harness:" + run_id
        _write_run(run_id, [_ev_opener(), _ev_text()], backdate_s=QUIET_S + 30.0)
        ghost_meta = {"id": sid, "status": "running", "turn_idle": True}
        self.assertFalse(_server._is_session_busy(sid, ghost_meta, fast_only=True))
        plain_meta = {"id": sid, "status": "running"}
        self.assertTrue(_server._is_session_busy(sid, plain_meta, fast_only=True))


class TestEnrichGhost(_GhostBase):
    def test_enrich_keeps_running_status_and_flags_turn_idle(self):
        run_id = _next_run_id()
        meta_path, events_path = _write_run(
            run_id, [_ev_opener(), _ev_thinking(), _ev_text()], backdate_s=QUIET_S + 30.0
        )
        raw = _read_meta(meta_path)
        out = _server._enrich_harness_entry(raw, run_id, events_path=events_path)
        self.assertEqual(str(out.get("status") or ""), "running")
        self.assertTrue(bool(out.get("turn_idle")))

    def test_enrich_active_turn_has_turn_idle_false(self):
        run_id = _next_run_id()
        meta_path, events_path = _write_run(run_id, [_ev_opener(), _ev_thinking()])
        raw = _read_meta(meta_path)
        out = _server._enrich_harness_entry(raw, run_id, events_path=events_path)
        self.assertEqual(str(out.get("status") or ""), "running")
        self.assertFalse(bool(out.get("turn_idle")))

    def test_enrich_resolves_events_path_from_disk(self):
        run_id = _next_run_id()
        meta_path, _events_path = _write_run(
            run_id, [_ev_opener(), _ev_text()], backdate_s=QUIET_S + 30.0
        )
        raw = _read_meta(meta_path)
        out = _server._enrich_harness_entry(raw, run_id)
        self.assertTrue(bool(out.get("turn_idle")))


class TestPulseDrain(_GhostBase):
    def test_ghost_is_not_active_for_restart(self):
        run_id = _next_run_id()
        sid = "harness:" + run_id
        _write_run(run_id, [_ev_opener(), _ev_text()], backdate_s=QUIET_S + 30.0)
        meta = {"id": sid, "status": "running", "pid": os.getpid()}
        self.assertFalse(_server._is_session_active_for_restart(meta))
        self.assertFalse(_server._is_session_active_for_restart(meta, fast_only=True))

    def test_registry_ghost_does_not_hold_drain(self):
        run_id = _next_run_id()
        sid = "harness:" + run_id
        _write_run(run_id, [_ev_opener(), _ev_text()], backdate_s=QUIET_S + 30.0)
        meta = {"id": sid, "status": "running", "pid": os.getpid()}
        reg = _server._ACTIVE_PROVIDER_RUNS
        reg.add(sid)
        try:
            self.assertFalse(_server._is_session_active_for_restart(meta))
        finally:
            reg.discard(sid)

    def test_active_turn_stays_active_for_restart(self):
        run_id = _next_run_id()
        sid = "harness:" + run_id
        _write_run(run_id, [_ev_opener(), _ev_thinking()])
        meta = {"id": sid, "status": "running", "pid": os.getpid()}
        self.assertTrue(_server._is_session_active_for_restart(meta))

    def test_snapshot_active_count_drops_when_one_live_run_is_ghost(self):
        ghost_run = _next_run_id()
        active_run = _next_run_id()
        _write_run(ghost_run, [_ev_opener(), _ev_text()], backdate_s=QUIET_S + 30.0)
        _write_run(active_run, [_ev_opener(), _ev_thinking()])
        sessions = [
            {"id": "harness:" + ghost_run, "status": "running", "pid": os.getpid()},
            {"id": "harness:" + active_run, "status": "running", "pid": os.getpid()},
        ]
        snap = _restart_drain.collect_active_runs_snapshot(_server, use_cache=False, sessions=sessions)
        self.assertEqual(set(snap.get("active_run_ids") or []), {"harness:" + active_run})
        self.assertEqual(int(snap.get("active_count") or 0), 1)

    def test_snapshot_reaches_zero_when_all_runs_are_ghosts(self):
        ghost_a = _next_run_id()
        ghost_b = _next_run_id()
        _write_run(ghost_a, [_ev_opener(), _ev_text()], backdate_s=QUIET_S + 30.0)
        _write_run(ghost_b, [_ev_opener(), _ev_result()], backdate_s=QUIET_S + 30.0)
        sessions = [
            {"id": "harness:" + ghost_a, "status": "running", "pid": os.getpid()},
            {"id": "harness:" + ghost_b, "status": "running", "pid": os.getpid()},
        ]
        snap = _restart_drain.collect_active_runs_snapshot(_server, use_cache=False, sessions=sessions)
        self.assertEqual(int(snap.get("active_count") or 0), 0)
        self.assertEqual(list(snap.get("active_run_ids") or []), [])


class TestClearEscapeHatch(_GhostBase):
    def test_clear_succeeds_on_ghost_with_in_place_mode(self):
        run_id = _next_run_id()
        sid = "harness:" + run_id
        meta_path, _events_path = _write_run(
            run_id, [_ev_opener(), _ev_text()], backdate_s=QUIET_S + 30.0
        )
        status, body = _session_ops.clear_session(sid, {"mode": "in_place"}, caller=HUMAN, srv=_server)
        self.assertEqual(int(status), 200)
        self.assertTrue(bool(body.get("ok")))
        self.assertEqual(str(body.get("mode") or ""), "in_place_reset")
        cur = _read_meta(meta_path)
        self.assertIsNone(cur.get("session_id"))

    def test_mid_turn_text_followed_by_tool_use_stays_busy_not_ghost(self):
        # MF-2 regression: mid-turn assistant text followed by tool_use or tool_result
        # + quiet >10s must NOT read as turn_idle (long tool execution is still active).
        run_id = _next_run_id()
        sid = "harness:" + run_id
        ev_tool_use = {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "pytest"}}]},
        }
        meta_path, events_path = _write_run(
            run_id, [_ev_opener(), _ev_text(), ev_tool_use], backdate_s=QUIET_S + 30.0
        )
        self.assertFalse(_server._harness_turn_idle(_read_meta(meta_path), events_path, canonical_id=sid))
        self.assertTrue(_server._is_session_busy(sid))

    def test_mid_turn_text_followed_by_tool_result_stays_busy_not_ghost(self):
        run_id = _next_run_id()
        sid = "harness:" + run_id
        ev_tool_res = {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
        }
        meta_path, events_path = _write_run(
            run_id, [_ev_opener(), _ev_text(), ev_tool_res], backdate_s=QUIET_S + 30.0
        )
        self.assertFalse(_server._harness_turn_idle(_read_meta(meta_path), events_path, canonical_id=sid))
        self.assertTrue(_server._is_session_busy(sid))

    def test_clear_refuses_active_turn(self):
        run_id = _next_run_id()
        sid = "harness:" + run_id
        _write_run(run_id, [_ev_opener(), _ev_thinking()])
        status, body = _session_ops.clear_session(sid, {"mode": "in_place"}, caller=HUMAN, srv=_server)
        self.assertEqual(int(status), 409)
        self.assertEqual(str(body.get("code") or ""), "session_busy")


def _extract_inline_js(html):
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


class TestSendNowWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_busy_predicates_honor_turn_idle(self):
        self.assertIn('state.activeMeta.status === "running" && !state.activeMeta.turn_idle', self.html)
        self.assertIn('s.status === "running" && !s.turn_idle', self.html)
        self.assertIn('(status === "running" && !meta.turn_idle) || state.replyInFlight', self.html)
        self.assertIn('(s.status !== "running" || s.turn_idle)', self.html)

    def test_send_now_button_and_click_gate_present(self):
        self.assertIn("data-q-send-now", self.html)
        self.assertIn("sendNow && !isCurrentTargetBusy()", self.html)

    def test_reply_gates_use_the_turn_idle_aware_busy_predicate(self):
        server_src = (WOLFEDEN_DIR / "server.py").read_text(encoding="utf-8")
        self.assertIn('_is_session_busy("harness:%s" % run_id, meta)', server_src)
        session_ops_src = (WOLFEDEN_DIR / "session_ops.py").read_text(encoding="utf-8")
        self.assertIn("srv._is_session_busy(canonical_id, meta)", session_ops_src)

    def test_inline_js_parses_under_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        js = _extract_inline_js(self.html)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write(js)
            js_path = fh.name
        try:
            proc = subprocess.run([node, "--check", js_path], capture_output=True, text=True, timeout=180)
            self.assertEqual(int(proc.returncode), 0, str(proc.stderr)[-2000:])
        finally:
            os.unlink(js_path)

    def test_is_current_target_busy_logic_under_node(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        start = self.html.index("function isCurrentTargetBusy()")
        end = self.html.index("function renderQueuedMessagesBar()", start)
        snippet = self.html[start:end]
        harness = (
            "const state = { activeCouncilId: null, activeCouncil: null, activeMeta: null, replyInFlight: false };\n"
            + snippet
            + '''
const chk = (meta, inFlight, councilId, council, want) => {
  state.activeMeta = meta;
  state.replyInFlight = inFlight;
  state.activeCouncilId = councilId;
  state.activeCouncil = council;
  const got = isCurrentTargetBusy();
  if (got !== want) {
    console.error("FAIL: got " + String(got) + " want " + String(want));
    process.exit(1);
  }
};
chk({ status: "running", turn_idle: true }, false, null, null, false);
chk({ status: "running" }, false, null, null, true);
chk(null, false, null, null, false);
chk({ status: "running", turn_idle: true }, true, null, null, true);
chk(null, false, "c1", { status: "running" }, true);
console.log("ok");
'''
        )
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as fh:
            fh.write(harness)
            js_path = fh.name
        try:
            proc = subprocess.run([node, js_path], capture_output=True, text=True, timeout=60)
            self.assertEqual(int(proc.returncode), 0, str(proc.stderr)[-2000:])
            self.assertIn("ok", proc.stdout)
        finally:
            os.unlink(js_path)


if __name__ == "__main__":
    unittest.main()