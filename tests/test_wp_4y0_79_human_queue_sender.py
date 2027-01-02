"""Hermetic regression tests for wp-4y0.79: queued human composer sender stamping.

Covers:
1. ``composer_queue_drain.drain_thread_composer_queue`` ->
   ``server._deliver_parent_callback_to_thread(tid, text, sender="human")``
   across ``agy_cli``, ``codex_cli``, ``claude`` warm pool, and cold worker
   fallback (with subprocess/pool spawns mocked) writes ``harness_user`` with
   ``sender == "user"``, no ``sender_meta``, ``last_turn_sender == "user"``,
   and ``triggered_by_callback is False``; transcript normalization renders
   ``sender == "You"``, ``sender_type == "user"``, ``explicit_human is True``.
2. ``queue_interrupt._deliver_composer_item_now`` with ``sender="human"``
   likewise produces a human ``"You"`` turn (never ``"Beta Callback"``).
3. Direct ``_normalize_harness_event`` of ``harness_user`` with ``sender="human"``,
   ``sender="user"``, or ``sender=""`` (no inter-agent envelope or ``sender_meta``)
   renders as ``"You"`` / ``sender_type="user"`` / ``explicit_human=True``;
   ``sender="human"`` with an inter-agent envelope or ``sender_meta`` stays
   ``explicit_human=False``.
4. Genuine ``"beta_callback"`` and ``"bridge"`` / ``"bridge_dispatch"`` deliveries
   (and explicit inter-agent ``sender_meta``) still render as ``"Beta Callback"`` /
   inter-agent sender with zero regression.
"""

from __future__ import annotations

import base64
import io
import json
import pathlib
import sys
import tempfile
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

import composer_queue_drain  # noqa: E402
import providers as _providers  # noqa: E402
import queue_interrupt  # noqa: E402
import queue_triage  # noqa: E402
import server as _server  # noqa: E402


class _FakeProc:
    def __init__(self, pid: int = 424242) -> None:
        self.pid = pid
        self.stdin = io.StringIO()
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")
        self.returncode = 0

    def poll(self) -> int:
        return 0

    def wait(self, timeout: float | None = None) -> int:
        return 0


def _write_harness_session(runs_dir: pathlib.Path, run_id: str, meta: dict) -> tuple[pathlib.Path, pathlib.Path]:
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta_path = runs_dir / f"{run_id}.meta.json"
    events_path = runs_dir / f"{run_id}.events.jsonl"
    meta_path.write_text(json.dumps(meta) + "\n", encoding="utf-8", newline="\n")
    events_path.write_text("", encoding="utf-8", newline="\n")
    return meta_path, events_path


def _read_events(events_path: pathlib.Path) -> list[dict]:
    lines = [ln for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


def _make_fake_warm_pool(events_path: pathlib.Path | None = None) -> mock.MagicMock:
    pool = mock.MagicMock()

    def _send_message(*args, **kwargs):
        if events_path is not None:
            sender = kwargs.get("sender") or "user"
            ev = {
                "type": "harness_user",
                "timestamp": "2027-01-02T15:00:00Z",
                "sender": sender,
                "text": kwargs.get("display_text") if kwargs.get("display_text") is not None else args[4],
            }
            clean_sm = _server._sanitize_sender_meta(kwargs.get("sender_meta"))
            if clean_sm:
                ev["sender_meta"] = clean_sm
            with events_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        return mock.MagicMock()

    pool.send_message.side_effect = _send_message
    return pool


class TestHumanQueueSender(unittest.TestCase):
    def setUp(self) -> None:
        composer_queue_drain._reset_drain_state()
        queue_interrupt._reset_interrupt_state()
        queue_triage._reset_queue_triage_state()

    def tearDown(self) -> None:
        composer_queue_drain._reset_drain_state()
        queue_interrupt._reset_interrupt_state()
        queue_triage._reset_queue_triage_state()

    def _patch_server(self, runs_dir: pathlib.Path, cfg_path: pathlib.Path, warm_pool: mock.MagicMock):
        return [
            mock.patch.object(_server, "RUNS_DIR", runs_dir),
            mock.patch.object(_server, "EXTRA_RUNS_DIRS", []),
            mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path),
            mock.patch.object(_server, "_WARM_POOL", warm_pool),
            mock.patch.object(_server, "_pid_alive", return_value=False),
            mock.patch.object(_server, "_is_session_busy", return_value=False),
            mock.patch.object(_server, "_attach_git_pr", return_value=None),
            mock.patch.object(_server, "_schedule_parent_queue_drain", return_value=None),
            mock.patch.object(_server, "_update_harness_meta_atomic", wraps=_server._update_harness_meta_atomic),
        ]

    def _assert_human_event_and_item(self, ev: dict, expected_text: str) -> None:
        self.assertEqual(ev["type"], "harness_user")
        self.assertEqual(ev["sender"], "user")
        self.assertNotIn("sender_meta", ev)
        self.assertEqual(ev["text"], expected_text)
        items = _server._normalize_harness_event(ev)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["kind"], "user")
        self.assertEqual(item["sender"], "You")
        self.assertEqual(item["sender_type"], "user")
        self.assertTrue(item["explicit_human"])
        self.assertNotIn("sender_meta", item)

    def test_composer_drain_agy_cli_stamps_human_as_you(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": False}) + "\n", encoding="utf-8")
            meta_path, events_path = _write_harness_session(runs_dir, "agy-1", {
                "run_id": "agy-1",
                "label": "Alpha AGY",
                "role": "alpha",
                "model": "antigravity-pro",
                "cwd": tmp,
                "status": "done",
                "session_id": "11111111-2222-3333-4444-555555555555",
            })
            tid = "harness:agy-1"
            queue_triage.enqueue_message(tid, "hello from queue")
            warm_pool = _make_fake_warm_pool(events_path)

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", warm_pool), \
                 mock.patch.object(_server, "_pid_alive", return_value=False), \
                 mock.patch.object(_server, "_is_session_busy", return_value=False), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value={"effective_model": "antigravity-pro", "transport": "agy_cli"}), \
                 mock.patch.object(_providers, "_find_agy_bin", return_value="fake-agy"), \
                 mock.patch.object(_server.subprocess, "Popen", return_value=_FakeProc()) as m_popen:
                res = composer_queue_drain.drain_thread_composer_queue(tid, srv=_server)

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["drained"], 1)
            self.assertEqual(m_popen.call_count, 1)
            events = [e for e in _read_events(events_path) if e.get("type") == "harness_user"]
            self.assertEqual(len(events), 1)
            self._assert_human_event_and_item(events[0], "hello from queue")
            disk_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_meta["last_turn_sender"], "user")
            self.assertFalse(disk_meta["triggered_by_callback"])

    def test_composer_drain_codex_cli_stamps_human_as_you(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": False}) + "\n", encoding="utf-8")
            meta_path, events_path = _write_harness_session(runs_dir, "codex-1", {
                "run_id": "codex-1",
                "label": "Alpha Codex",
                "role": "alpha",
                "model": "codex-gpt",
                "cwd": tmp,
                "status": "done",
                "session_id": "11111111-2222-3333-4444-555555555555",
            })
            tid = "harness:codex-1"
            queue_triage.enqueue_message(tid, "hello from queue")
            warm_pool = _make_fake_warm_pool(events_path)

            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", warm_pool), \
                 mock.patch.object(_server, "_pid_alive", return_value=False), \
                 mock.patch.object(_server, "_is_session_busy", return_value=False), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value={"effective_model": "codex-gpt", "transport": "codex_cli"}), \
                 mock.patch.object(_providers, "_find_codex_bin", return_value="fake-codex"), \
                 mock.patch.object(_server.subprocess, "Popen", return_value=_FakeProc()) as m_popen:
                res = composer_queue_drain.drain_thread_composer_queue(tid, srv=_server)

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["drained"], 1)
            self.assertEqual(m_popen.call_count, 1)
            events = [e for e in _read_events(events_path) if e.get("type") == "harness_user"]
            self.assertEqual(len(events), 1)
            self._assert_human_event_and_item(events[0], "hello from queue")
            disk_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_meta["last_turn_sender"], "user")
            self.assertFalse(disk_meta["triggered_by_callback"])

    def test_composer_drain_claude_warm_and_cold_stamp_human_as_you(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            sid = "11111111-2222-3333-4444-555555555555"
            meta_path, events_path = _write_harness_session(runs_dir, "claude-1", {
                "run_id": "claude-1",
                "label": "Alpha Claude",
                "role": "alpha",
                "model": "claude-opus",
                "cwd": tmp,
                "status": "done",
                "session_id": sid,
            })
            tid = "harness:claude-1"

            # Warm pool path
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": True}) + "\n", encoding="utf-8")
            queue_triage.enqueue_message(tid, "hello warm queue")
            warm_pool = _make_fake_warm_pool(events_path)
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", warm_pool), \
                 mock.patch.object(_server, "_pid_alive", return_value=False), \
                 mock.patch.object(_server, "_is_session_busy", return_value=False), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value={"effective_model": "claude-opus", "transport": "claude_cli"}):
                res = composer_queue_drain.drain_thread_composer_queue(tid, srv=_server)

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["drained"], 1)
            kw = warm_pool.send_message.call_args.kwargs
            self.assertEqual(kw["sender"], "user")
            self.assertIsNone(kw["sender_meta"])
            events = [e for e in _read_events(events_path) if e.get("type") == "harness_user"]
            self.assertEqual(len(events), 1)
            self._assert_human_event_and_item(events[0], "hello warm queue")
            disk_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_meta["last_turn_sender"], "user")
            self.assertFalse(disk_meta["triggered_by_callback"])

            # Cold _launch_worker path
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": False}) + "\n", encoding="utf-8")
            queue_triage.enqueue_message(tid, "hello cold queue")
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", _make_fake_warm_pool()), \
                 mock.patch.object(_server, "_pid_alive", return_value=False), \
                 mock.patch.object(_server, "_is_session_busy", return_value=False), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value={"effective_model": "claude-opus", "transport": "claude_cli"}), \
                 mock.patch.object(_server, "_launch_worker", return_value=_FakeProc()) as m_cold:
                res_cold = composer_queue_drain.drain_thread_composer_queue(tid, srv=_server)

            self.assertTrue(res_cold["ok"], res_cold)
            self.assertEqual(res_cold["drained"], 1)
            cold_kw = m_cold.call_args.kwargs
            self.assertEqual(cold_kw["sender"], "user")
            self.assertIsNone(cold_kw["sender_meta"])

    def test_native_claude_source_normalizes_human_sender_to_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": True}) + "\n", encoding="utf-8")
            sid = "11111111-2222-3333-4444-555555555555"
            enc = base64.urlsafe_b64encode(f"proj/{sid}.jsonl".encode("utf-8")).decode("ascii").rstrip("=")
            claude_tid = f"claude:{enc}"
            fake_session = {
                "id": claude_tid,
                "source": "claude",
                "session_id": sid,
                "cwd": tmp,
                "model": "claude-opus",
                "label": "Native Claude",
            }
            warm_pool = _make_fake_warm_pool()
            with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_list_sessions", return_value=[fake_session]), \
                 mock.patch.object(_server, "_is_session_busy", return_value=False), \
                 mock.patch.object(_server, "_WARM_POOL", warm_pool):
                ok, err = _server._deliver_parent_callback_to_thread(claude_tid, "queued native", sender="human")
            self.assertTrue(ok, err)
            self.assertEqual(warm_pool.send_message.call_args.kwargs["sender"], "user")

    def test_queue_interrupt_deliver_composer_item_now_stamps_human_as_you(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": True}) + "\n", encoding="utf-8")
            meta_path, events_path = _write_harness_session(runs_dir, "int-1", {
                "run_id": "int-1",
                "label": "Alpha Int",
                "role": "alpha",
                "model": "claude-opus",
                "cwd": tmp,
                "status": "done",
                "session_id": "11111111-2222-3333-4444-555555555555",
            })
            warm_pool = _make_fake_warm_pool(events_path)
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", warm_pool), \
                 mock.patch.object(_server, "_pid_alive", return_value=False), \
                 mock.patch.object(_server, "_is_session_busy", return_value=False), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value={"effective_model": "claude-opus", "transport": "claude_cli"}):
                ok, err = queue_interrupt._deliver_composer_item_now(
                    _server,
                    "harness:int-1",
                    {"id": "q-1", "text": "[Beta Completed] I pasted this text myself"},
                )
            self.assertTrue(ok, err)
            kw = warm_pool.send_message.call_args.kwargs
            self.assertEqual(kw["sender"], "user")
            self.assertIsNone(kw["sender_meta"])
            events = [e for e in _read_events(events_path) if e.get("type") == "harness_user"]
            self.assertEqual(len(events), 1)
            self._assert_human_event_and_item(events[0], "[Beta Completed] I pasted this text myself")
            disk_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_meta["last_turn_sender"], "user")
            self.assertFalse(disk_meta["triggered_by_callback"])

    def test_normalize_harness_event_human_and_empty_senders(self) -> None:
        for raw_sender in ("human", "HUMAN", "user", ""):
            item = _server._normalize_harness_event({
                "type": "harness_user",
                "sender": raw_sender,
                "text": "Queued human turn",
                "timestamp": "2027-01-02T15:00:00Z",
            })[0]
            self.assertEqual(item["sender"], "You", raw_sender)
            self.assertEqual(item["sender_type"], "user", raw_sender)
            self.assertTrue(item["explicit_human"], raw_sender)
            self.assertNotIn("sender_meta", item, raw_sender)

        # If sender_meta or an inter-agent envelope is attached, never spoof explicit_human=True.
        wrapped = _server._normalize_harness_event({
            "type": "harness_user",
            "sender": "human",
            "text": "Forwarded note",
            "sender_meta": {"name": "Sara", "kind": "agent"},
            "timestamp": "2027-01-02T15:00:00Z",
        })[0]
        self.assertFalse(wrapped["explicit_human"])
        self.assertEqual(wrapped["sender"], "Sara")

    def test_beta_callback_and_bridge_senders_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            runs_dir = pathlib.Path(tmp) / "runs"
            cfg_path = pathlib.Path(tmp) / "wolfeden.json"
            cfg_path.write_text(json.dumps({"warm_sessions_enabled": True}) + "\n", encoding="utf-8")
            meta_path, events_path = _write_harness_session(runs_dir, "cb-1", {
                "run_id": "cb-1",
                "label": "Alpha CB",
                "role": "alpha",
                "model": "claude-opus",
                "cwd": tmp,
                "status": "done",
                "session_id": "11111111-2222-3333-4444-555555555555",
            })
            warm_pool = _make_fake_warm_pool(events_path)
            with mock.patch.object(_server, "RUNS_DIR", runs_dir), \
                 mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
                 mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", cfg_path), \
                 mock.patch.object(_server, "_WARM_POOL", warm_pool), \
                 mock.patch.object(_server, "_pid_alive", return_value=False), \
                 mock.patch.object(_server, "_is_session_busy", return_value=False), \
                 mock.patch.object(_server, "_attach_git_pr", return_value=None), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value={"effective_model": "claude-opus", "transport": "claude_cli"}):
                ok_cb, err_cb = _server._deliver_parent_callback_to_thread(
                    "harness:cb-1",
                    "[Beta Completed]\n- Status: done\n\nAll tests green.",
                    sender="beta_callback",
                )
                ok_br, err_br = _server._deliver_parent_callback_to_thread(
                    "harness:cb-1",
                    "Bridge ping from Sara",
                    sender="bridge_dispatch",
                    sender_meta={"name": "Sara", "kind": "bridge_dispatch", "handle": "sara"},
                )
            self.assertTrue(ok_cb, err_cb)
            self.assertTrue(ok_br, err_br)
            events = [e for e in _read_events(events_path) if e.get("type") == "harness_user"]
            self.assertEqual(len(events), 2)

            cb_item = _server._normalize_harness_event(events[0])[0]
            self.assertEqual(cb_item["sender"], "Beta Callback")
            self.assertEqual(cb_item["sender_type"], "beta_callback")
            self.assertFalse(cb_item["explicit_human"])

            br_item = _server._normalize_harness_event(events[1])[0]
            self.assertEqual(br_item["sender"], "Sara")
            self.assertEqual(br_item["sender_type"], "bridge_dispatch")
            self.assertFalse(br_item["explicit_human"])


if __name__ == "__main__":
    unittest.main()
