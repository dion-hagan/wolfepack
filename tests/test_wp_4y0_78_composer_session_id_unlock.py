"""Hermetic regression tests for wp-4y0.78: composer locking on missing session_id.

Covers:
1. ``server._enrich_harness_entry``:
   - Running harness session with ``session_id=None`` and valid ``cwd`` -> ``can_reply`` is ``True``.
   - Running harness session with ``rotated_to`` set -> ``can_reply`` is ``False``.
   - Running harness session with missing/empty ``cwd`` -> ``can_reply`` is ``False``.
2. ``server._spawn_agy_run_thread`` / ``_run_agy_cli`` stream persistence:
   - When ``init`` omits ``conversation_id`` and a subsequent ``step_update`` (or top-level
     stream event) carries ``conversation_id``, ``meta.json`` persists ``session_id`` and
     ``agy_conversation_id`` immediately (before ``result``) and only once per unique id.
   - When ``init`` carries ``conversation_id``, it rides in the single ``init`` write.
3. ``packages/wolfeden/index.html`` defense-in-depth composer state (Node harness):
   - Running non-rotated harness session with ``cwd`` stays enabled & queueable even when
     ``can_reply: false`` / ``session_id: null`` (never shows ``"Waiting for session_id..."``).
   - ``rotated_to``, ``antigravity``, missing ``cwd``, and direct-msg guard stay locked.
4. Monolith Freeze (§22) & LF/no-BOM hygiene for the touched files.
"""

from __future__ import annotations

import io
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
for _p in (str(ROOT), str(ROOT / "packages" / "wolfeden")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from tests import _isolation
except ImportError:  # pragma: no cover
    sys.path.insert(0, str(ROOT))
    from tests import _isolation

_isolation.install_test_sandbox()

import agy_reaper as _agy_reaper  # noqa: E402
import server as _server  # noqa: E402

SERVER_PY = ROOT / "packages" / "wolfeden" / "server.py"
INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"
NODE = shutil.which("node")


def _write_json(path: pathlib.Path, obj: dict) -> None:
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8", newline="\n")


class _FakeProc:
    def __init__(self, pid: int, stdout_lines: list[str], stderr_text: str = "", rc: int = 0):
        self.pid = pid
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("".join(line + "\n" for line in stdout_lines))
        self.stderr = io.StringIO(stderr_text)
        self._rc = rc
        self.returncode = rc

    def poll(self):
        return self._rc

    def wait(self, timeout=None):
        return self._rc

    def terminate(self):
        pass

    def kill(self):
        pass


class TestEnrichHarnessEntryCanReply(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-4y0-78-enrich-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd = self.tmp / "repo"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self._orig_runs_dir = _server.RUNS_DIR
        _server.RUNS_DIR = self.runs_dir
        self.addCleanup(lambda: setattr(_server, "RUNS_DIR", self._orig_runs_dir))

    def _enrich(self, meta: dict, run_id: str) -> dict:
        events_path = self.runs_dir / f"{run_id}.events.jsonl"
        events_path.write_text("", encoding="utf-8", newline="\n")
        with mock.patch.object(_server, "_reconcile_harness_status", return_value=meta.get("status", "running")), \
             mock.patch.object(_server, "_harness_turn_idle", return_value=False), \
             mock.patch.object(_server, "_git_branch_for", return_value=(None, None)), \
             mock.patch.object(_server._WARM_POOL, "info", return_value=None):
            return _server._enrich_harness_entry(meta, run_id, events_path=events_path)

    def test_running_harness_without_session_id_is_replyable_with_cwd(self) -> None:
        entry = self._enrich(
            {"run_id": "r-nosid", "status": "running", "cwd": str(self.cwd), "session_id": None},
            "r-nosid",
        )
        self.assertEqual(entry["status"], "running")
        self.assertIsNone(entry["session_id"])
        self.assertTrue(entry["can_reply"])

    def test_running_harness_with_rotated_to_is_not_replyable(self) -> None:
        entry = self._enrich(
            {
                "run_id": "r-rot",
                "status": "running",
                "cwd": str(self.cwd),
                "session_id": None,
                "rotated_to": "harness:r-next",
            },
            "r-rot",
        )
        self.assertFalse(entry["can_reply"])

    def test_running_harness_without_cwd_is_not_replyable(self) -> None:
        for bad_cwd in (None, ""):
            with self.subTest(cwd=bad_cwd):
                entry = self._enrich(
                    {"run_id": "r-nocwd", "status": "running", "cwd": bad_cwd, "session_id": None},
                    "r-nocwd",
                )
                self.assertFalse(entry["can_reply"])


class TestAgyCliImmediateConversationPersistence(unittest.TestCase):
    CID_1 = "11111111-1111-4111-8111-111111111111"
    CID_2 = "22222222-2222-4222-8222-222222222222"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wp-4y0-78-agy-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd = self.tmp / "repo"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self._orig_runs_dir = _server.RUNS_DIR
        _server.RUNS_DIR = self.runs_dir
        _agy_reaper.reset_tracked_agy_procs()

        def _cleanup() -> None:
            _server.RUNS_DIR = self._orig_runs_dir
            _agy_reaper.reset_tracked_agy_procs()

        self.addCleanup(_cleanup)

    def _run_stream(self, run_id: str, stdout_lines: list[str]) -> tuple[dict, list[dict]]:
        meta_path = self.runs_dir / f"{run_id}.meta.json"
        _write_json(
            meta_path,
            {
                "run_id": run_id,
                "status": "running",
                "model": "helium",
                "cwd": str(self.cwd),
                "session_id": None,
                "agy_conversation_id": None,
            },
        )
        recorded_updates: list[dict] = []
        orig_update = _server._update_harness_meta_atomic

        def spy_update(path, updates, run_id=None):
            recorded_updates.append(dict(updates))
            return orig_update(path, updates, run_id=run_id)

        proc = _FakeProc(901, stdout_lines=stdout_lines, rc=0)
        with mock.patch.object(_server._providers, "_find_agy_bin", return_value="agy"), \
             mock.patch.object(_server._providers, "is_pup_sandbox_role", return_value=False), \
             mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=[]), \
             mock.patch.object(_server, "_thread_env", return_value={}), \
             mock.patch.object(_server, "_schedule_post_turn_auto_rotate"), \
             mock.patch.object(_server, "_maybe_notify_parent_on_child_done"), \
             mock.patch.object(_server, "_drain_parent_callback_queue"), \
             mock.patch.object(_server._agy_lifecycle, "retire_prior_run_tree", return_value={}), \
             mock.patch.object(_server, "_update_harness_meta_atomic", side_effect=spy_update), \
             mock.patch.object(_server.subprocess, "Popen", return_value=proc):
            _server._spawn_agy_run_thread(
                run_id=run_id,
                model="helium",
                cwd=str(self.cwd),
                prompt_text="Test immediate conv persistence",
                existing_conversation_id=None,
            )
            cid = f"harness:{run_id}"
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                with _server._PARENT_WAKE_LOCK:
                    active = cid in _server._ACTIVE_PROVIDER_RUNS
                if not active:
                    break
                time.sleep(0.02)
            else:
                self.fail(f"agy run thread for {run_id} did not finish")

        return json.loads(meta_path.read_text(encoding="utf-8")), recorded_updates

    def test_step_update_persists_conv_id_once_when_init_omits_it(self) -> None:
        lines = [
            json.dumps({"event": "init", "init": {"model": "helium"}}),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"conversation_id": self.CID_1, "step_type": "thinking", "text_delta": "hmm"},
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"conversation_id": self.CID_1, "step_type": "agent_response", "text_delta": "hi"},
                }
            ),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"conversation_id": self.CID_1, "step_type": "agent_response", "state": "DONE"},
                }
            ),
            json.dumps(
                {
                    "event": "result",
                    "result": {"status": "SUCCESS", "response": "hi", "usage": {}},
                }
            ),
        ]
        meta, updates = self._run_stream("agy-step-cid", lines)
        self.assertEqual(meta["session_id"], self.CID_1)
        self.assertEqual(meta["agy_conversation_id"], self.CID_1)
        # Expect: initial running write, init (no conv_id), single mid-stream conv_id write, final result write.
        mid_cid_writes = [
            u for u in updates
            if u.get("session_id") == self.CID_1 and "status" not in u and "billing_source" not in u
        ]
        self.assertEqual(len(mid_cid_writes), 1, updates)
        self.assertEqual(mid_cid_writes[0]["agy_conversation_id"], self.CID_1)

    def test_top_level_event_persists_new_conv_id_once_per_unique_id(self) -> None:
        lines = [
            json.dumps({"event": "init", "init": {"model": "helium"}}),
            json.dumps({"event": "heartbeat", "conversation_id": self.CID_1}),
            json.dumps({"event": "heartbeat", "conversation_id": self.CID_1}),
            json.dumps({"event": "heartbeat", "conversation_id": self.CID_2}),
            json.dumps({"event": "heartbeat", "conversation_id": self.CID_2}),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "usage": {}}}),
        ]
        meta, updates = self._run_stream("agy-top-cid", lines)
        self.assertEqual(meta["session_id"], self.CID_2)
        self.assertEqual(meta["agy_conversation_id"], self.CID_2)
        mid_cid_writes = [
            u for u in updates
            if "session_id" in u and "status" not in u and "billing_source" not in u
        ]
        self.assertEqual([u["session_id"] for u in mid_cid_writes], [self.CID_1, self.CID_2])

    def test_init_with_conv_id_writes_once_without_redundant_followup(self) -> None:
        lines = [
            json.dumps({"event": "init", "conversation_id": self.CID_1, "init": {"model": "helium"}}),
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"conversation_id": self.CID_1, "step_type": "agent_response", "text_delta": "ok"},
                }
            ),
            json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok", "usage": {}}}),
        ]
        meta, updates = self._run_stream("agy-init-cid", lines)
        self.assertEqual(meta["session_id"], self.CID_1)
        init_writes = [u for u in updates if u.get("billing_source") == "plan" and "status" not in u]
        self.assertEqual(len(init_writes), 1)
        self.assertEqual(init_writes[0]["session_id"], self.CID_1)
        self.assertEqual(init_writes[0]["agy_conversation_id"], self.CID_1)
        mid_cid_writes = [
            u for u in updates
            if "session_id" in u and "status" not in u and "billing_source" not in u
        ]
        self.assertEqual(mid_cid_writes, [])


class TestIndexHtmlComposerDefenseInDepth(unittest.TestCase):
    def test_composer_unlock_and_guards_under_node(self) -> None:
        if not NODE:
            self.skipTest("node not available on PATH")
        src = INDEX_HTML.read_text(encoding="utf-8")
        start_marker = "    const busy = (status === \"running\" && !meta.turn_idle) || state.replyInFlight;"
        end_marker = "    renderQueuedMessagesBar();"
        start = src.index(start_marker)
        end = src.index(end_marker, start)
        snippet = src[start:end]

        script = r"""
"use strict";
const assert = require("assert");
const snippet = __SNIPPET__;

function evalComposer(meta, opts = {}) {
  const status = meta.status || "idle";
  const state = { replyInFlight: Boolean(opts.replyInFlight), stopInFlight: false };
  const composerBridge = { active: Boolean(opts.bridgeActive), mode: "inbox" };
  const el = {
    replyInput: { disabled: true, placeholder: "" },
    replySend: { disabled: true },
    replyModel: { disabled: true },
    replyEffort: { disabled: true },
    replyPermMode: { disabled: true },
    replyCwd: { disabled: true, title: "" },
    attachImgBtn: { disabled: true },
    composerMobileImgBtn: { disabled: true },
    composerStatus: { textContent: "" },
  };
  let morphArgs = null;
  const isDirectMsgGuardLocked = (m) => Boolean(opts.directGuardLocked && m && !m.rotated_to);
  const directMsgRoleLabel = (m) => m.role || "subagent";
  const syncComposerActionMorph = (a) => { morphArgs = a; };
  const fn = new Function(
    "meta", "status", "state", "composerBridge", "el",
    "isDirectMsgGuardLocked", "directMsgRoleLabel", "syncComposerActionMorph",
    snippet
  );
  fn(meta, status, state, composerBridge, el, isDirectMsgGuardLocked, directMsgRoleLabel, syncComposerActionMorph);
  return { el, morphArgs };
}

// 1. Running non-rotated harness with cwd stays unlocked even if can_reply is false & session_id is null.
const r1 = evalComposer({
  id: "harness:run-1",
  source: "harness",
  status: "running",
  cwd: "C:/repo",
  session_id: null,
  can_reply: false,
  rotated_to: null,
});
assert.strictEqual(r1.el.replyInput.disabled, false);
assert.strictEqual(r1.el.replySend.disabled, false);
assert.strictEqual(r1.morphArgs.canReply, true);
assert.strictEqual(r1.el.replyInput.placeholder, "Agent is working — type to queue a follow-up message...");
assert.notStrictEqual(r1.el.replyInput.placeholder, "Waiting for session_id...");

// 2. Rotated running harness stays read-only.
const r2 = evalComposer({
  id: "harness:old",
  source: "harness",
  status: "running",
  cwd: "C:/repo",
  session_id: null,
  can_reply: false,
  rotated_to: "harness:new",
});
assert.strictEqual(r2.el.replyInput.disabled, true);
assert.strictEqual(r2.el.replySend.disabled, true);
assert.strictEqual(r2.morphArgs.canReply, false);
assert.strictEqual(r2.el.composerStatus.textContent, "Rotated shift (read-only)");

// 3. Antigravity IDE transcript stays read-only.
const r3 = evalComposer({
  id: "antigravity:ide-1",
  source: "antigravity",
  status: "running",
  cwd: "C:/repo",
  session_id: null,
  can_reply: false,
});
assert.strictEqual(r3.el.replyInput.disabled, true);
assert.strictEqual(r3.el.replySend.disabled, true);
assert.strictEqual(r3.el.composerStatus.textContent, "Read-only IDE transcript");

// 4. Running harness without cwd stays read-only.
const r4 = evalComposer({
  id: "harness:nocwd",
  source: "harness",
  status: "running",
  cwd: "",
  session_id: null,
  can_reply: false,
});
assert.strictEqual(r4.el.replyInput.disabled, true);
assert.strictEqual(r4.el.replySend.disabled, true);
assert.strictEqual(r4.el.composerStatus.textContent, "Read-only session");

// 5. Direct-message guard still locks composer when active.
const r5 = evalComposer(
  {
    id: "harness:pup-1",
    source: "harness",
    role: "pup",
    status: "running",
    cwd: "C:/repo",
    session_id: null,
    can_reply: true,
  },
  { directGuardLocked: true }
);
assert.strictEqual(r5.el.replyInput.disabled, true);
assert.strictEqual(r5.el.replySend.disabled, true);
assert.strictEqual(r5.morphArgs.canReply, false);
""".replace("__SNIPPET__", json.dumps(snippet))

        proc = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class TestMonolithFreezeAndHygiene(unittest.TestCase):
    def test_monolith_freeze_limits_and_no_new_inline_functions(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                str(FREEZE_SCRIPT),
                "--strict",
                "--json",
                "--max-server-py-net",
                "20",
                "--max-index-html-net",
                "10",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"{proc.stdout}\n{proc.stderr}")
        report = json.loads(proc.stdout)
        self.assertEqual(report.get("violations"), [], report)

    def test_lf_and_no_bom_hygiene(self) -> None:
        for path in (SERVER_PY, INDEX_HTML, pathlib.Path(__file__).resolve()):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF line endings in {path}")


if __name__ == "__main__":
    unittest.main()
