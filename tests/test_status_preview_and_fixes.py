"""Unit tests for atomic per-thread archive/pin, antigravity-cli brain scanning,
and iMessage-style agent status previews (storage, validation, SSE, handoff/compact, CLI helper, UI).
"""

import copy
import http.server
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import demo_data as _demo_data  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402
import setup as _setup  # noqa: E402


class _FakeHandler(_server.WolfeDenHandler):
    def __init__(self, headers=None):
        self.responses = []
        self.headers = (
            dict(headers)
            if headers is not None
            else {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        )
        self._headers_sent = []
        self.status_code = None

    def send_response(self, code, message=None):
        self.status_code = code

    def send_header(self, keyword, value):
        self._headers_sent.append((keyword, value))

    def end_headers(self):
        pass

    def _json(self, status, payload):
        self.responses.append((status, payload))


def _encode_seg(tid):
    return urllib.parse.quote(tid, safe="")


def _write_transcript(brain_root, conv_id, records, mtime=None):
    log_dir = brain_root / conv_id / ".system_generated" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / "transcript.jsonl"
    body = "\n".join(json.dumps(r) for r in records) + "\n"
    path.write_text(body, encoding="utf-8", newline="\n")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _write_harness_run(runs_dir, run_id, cwd, *, status="done", session_id="11111111-2222-3333-4444-555555555555", agy_conv_id=None):
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "run_id": run_id,
        "label": "Test Thread " + run_id,
        "role": "beta",
        "model": "claude-sonnet",
        "cwd": str(cwd),
        "status": status,
        "session_id": session_id,
        "agy_conversation_id": agy_conv_id,
        "started_at": "2026-12-18T05:00:00Z",
        "updated_at": "2026-12-18T05:05:00Z",
    }
    (runs_dir / ("%s.meta.json" % run_id)).write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    (runs_dir / ("%s.events.jsonl" % run_id)).write_text("", encoding="utf-8", newline="\n")
    return meta


class AtomicArchivePinTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cfg_path = pathlib.Path(self._tmp.name) / "wolfeden.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_archive_and_pin_endpoints_are_atomic_and_mutually_exclusive(self):
        h = _FakeHandler()
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "DEMO_MODE", False):
            # Pin thread A
            h._post_session_pin(_encode_seg("harness:t-a"), {"pinned": True})
            self.assertEqual(h.responses[-1][0], 200)
            self.assertTrue(h.responses[-1][1]["pinned"])
            self.assertFalse(h.responses[-1][1]["archived"])
            self.assertIn("harness:t-a", h.responses[-1][1]["pinned_ids"])

            # Archive thread A -> automatically removes from pinned_ids
            h._post_session_archive(_encode_seg("harness:t-a"), {"archived": True})
            self.assertEqual(h.responses[-1][0], 200)
            self.assertTrue(h.responses[-1][1]["archived"])
            self.assertFalse(h.responses[-1][1]["pinned"])
            self.assertIn("harness:t-a", h.responses[-1][1]["archived_ids"])
            self.assertNotIn("harness:t-a", h.responses[-1][1]["pinned_ids"])

            # Pinning thread A again -> automatically removes from archived_ids
            h._post_session_pin(_encode_seg("harness:t-a"), {"pinned": True})
            self.assertEqual(h.responses[-1][0], 200)
            self.assertTrue(h.responses[-1][1]["pinned"])
            self.assertFalse(h.responses[-1][1]["archived"])
            self.assertNotIn("harness:t-a", h.responses[-1][1]["archived_ids"])

            # Unarchiving also clears alias_ids if present
            _server._write_wolfeden_config({"archived_ids": ["harness:t-b", "claude:alias-b"]})
            h._post_session_archive(_encode_seg("harness:t-b"), {"archived": False, "alias_ids": ["claude:alias-b"]})
            self.assertEqual(h.responses[-1][0], 200)
            self.assertEqual(h.responses[-1][1]["archived_ids"], [])

    def test_batch_archive_and_validation_and_demo_mode_guards(self):
        h = _FakeHandler()
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "DEMO_MODE", False):
            h._post_sessions_archive_batch({"ids": ["harness:p1", "harness:p2"], "archived": True})
            self.assertEqual(h.responses[-1][0], 200)
            self.assertEqual(h.responses[-1][1]["archived_ids"], ["harness:p1", "harness:p2"])

            # Invalid payloads rejected
            h._post_session_archive(_encode_seg("../escape"), {"archived": True})
            self.assertEqual(h.responses[-1][0], 400)
            h._post_session_archive(_encode_seg("harness:p1"), {"archived": "yes"})
            self.assertEqual(h.responses[-1][0], 400)
            h._post_session_pin(_encode_seg("harness:p1"), {"pinned": 1})
            self.assertEqual(h.responses[-1][0], 400)
            h._post_sessions_archive_batch({"ids": [], "archived": True})
            self.assertEqual(h.responses[-1][0], 400)
            h._post_sessions_archive_batch({"ids": ["bad-id"], "archived": True})
            self.assertEqual(h.responses[-1][0], 400)

        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "DEMO_MODE", True):
            h._post_session_archive(_encode_seg("harness:p1"), {"archived": True})
            self.assertEqual(h.responses[-1][0], 403)
            h._post_session_pin(_encode_seg("harness:p1"), {"pinned": True})
            self.assertEqual(h.responses[-1][0], 403)
            h._post_sessions_archive_batch({"ids": ["harness:p1"], "archived": True})
            self.assertEqual(h.responses[-1][0], 403)

    def test_concurrent_archive_and_pin_mutations_never_resurrect_or_drop_updates(self):
        errors = []
        barrier = threading.Barrier(20)

        def _worker(idx):
            try:
                barrier.wait(timeout=5.0)
                if idx < 12:
                    _server._set_thread_archived("harness:arch-%02d" % idx, True)
                else:
                    _server._set_thread_pinned("harness:pin-%02d" % idx, True)
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "_list_sessions", return_value=[]):
            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(20)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

        self.assertEqual(errors, [])
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["archived_ids"]), 12)
        self.assertEqual(len(saved["pinned_ids"]), 8)
        for i in range(12):
            self.assertIn("harness:arch-%02d" % i, saved["archived_ids"])
        for i in range(12, 20):
            self.assertIn("harness:pin-%02d" % i, saved["pinned_ids"])
        # No leftover temp files from atomic writes
        leftovers = list(self.cfg_path.parent.glob("*.tmp"))
        self.assertEqual(leftovers, [])

    def test_archive_at_500_cap_retains_newly_archived_thread(self):
        initial = ["harness:old-%04d" % i for i in range(500)]
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "_list_sessions", return_value=[]):
            _server._write_wolfeden_config({"archived_ids": initial})
            res = _server._set_thread_archived("harness:brand-new-501", True)
            # archived_ids carries no FIFO cap: staleness is garbage-collected against
            # live sessions (an empty scan is a no-op), so the 501st archive evicts
            # nothing and keeps every previous entry.
            self.assertEqual(len(res["archived_ids"]), 501)
            self.assertIn("harness:brand-new-501", res["archived_ids"])
            self.assertIn("harness:old-0000", res["archived_ids"])


class AntigravityCliBrainDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ide_brain = pathlib.Path(self._tmp.name) / "antigravity" / "brain"
        self.cli_brain = pathlib.Path(self._tmp.name) / "antigravity-cli" / "brain"
        self.ide_brain.mkdir(parents=True)
        self.cli_brain.mkdir(parents=True)
        with _agy_store._CACHE_LOCK:
            _agy_store._SUMMARY_CACHE.clear()
            _agy_store._ITEMS_CACHE.clear()

    def tearDown(self):
        with _agy_store._CACHE_LOCK:
            _agy_store._SUMMARY_CACHE.clear()
            _agy_store._ITEMS_CACHE.clear()
        self._tmp.cleanup()

    def test_scans_both_ide_and_cli_brains_and_links_neon_pups(self):
        ide_conv = "11111111-1111-1111-1111-111111111111"
        cli_parent = "22222222-2222-2222-2222-222222222222"
        cli_pup = "33333333-3333-3333-3333-333333333333"
        cli_sys_pup = "44444444-4444-4444-4444-444444444444"

        _write_transcript(self.ide_brain, ide_conv, [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "created_at": "2026-12-18T04:00:00Z", "content": "IDE chat"},
        ])
        _write_transcript(self.cli_brain, cli_parent, [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "created_at": "2026-12-18T05:00:00Z", "content": "Lead Bram"},
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-18T05:01:00Z",
                "model": "gemini-4-neon-high",
                "tool_calls": [
                    {"name": "invoke_subagent", "args": {"Role": "\"Security Reviewer Pup\"", "TypeName": "\"research\""}},
                ],
            },
            {
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-18T05:01:05Z",
                "content": json.dumps({
                    "conversationId": cli_pup,
                    "logAbsoluteUri": "file:///C:/Users/Test/.gemini/antigravity-cli/brain/%s/.system_generated/logs/transcript.jsonl" % cli_pup,
                }),
            },
            # Parent later receives a SYSTEM_MESSAGE reply from its subagent; MUST NOT become a child of its own subagent!
            {
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-18T05:04:00Z",
                "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-18T05:04:00Z sender=%s content=Review complete\n</SYSTEM_MESSAGE>" % cli_pup,
            },
        ])
        _write_transcript(self.cli_brain, cli_pup, [
            {
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-18T05:01:06Z",
                "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-18T05:01:06Z sender=%s content=Audit the diff carefully\n</SYSTEM_MESSAGE>" % cli_parent,
            },
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-18T05:02:00Z",
                "model": "gemini-4-neon-high",
                "tool_calls": [
                    {"name": "read_file", "args": {"Path": "\"C:/Users/Test/.gemini/antigravity-cli/brain/scratch/tmp.txt\""}},
                    {"name": "read_file", "args": {"Path": "\"C:/code/wolfepack/packages/wolfeden/server.py\""}},
                ],
            },
        ])
        # Second Pup whose parent link is only visible via leading SYSTEM_MESSAGE sender=<cli_parent>
        _write_transcript(self.cli_brain, cli_sys_pup, [
            {
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-18T05:03:00Z",
                "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-18T05:03:00Z sender=%s content=Investigate archive race condition\n</SYSTEM_MESSAGE>" % cli_parent,
            },
        ])

        with mock.patch.object(_agy_store, "ANTIGRAVITY_BRAIN_DIR", self.ide_brain), \
             mock.patch.object(_agy_store, "ANTIGRAVITY_CLI_BRAIN_DIR", self.cli_brain):
            sessions = _agy_store.list_antigravity_sessions(limit=20, include_desktop=True)
            by_id = {s["id"]: s for s in sessions}

            self.assertIn("antigravity:" + ide_conv, by_id)
            self.assertIn("antigravity:" + cli_parent, by_id)
            self.assertIn("antigravity:" + cli_pup, by_id)
            self.assertIn("antigravity:" + cli_sys_pup, by_id)

            # Parent remains top-level (NOT flipped to child of its subagent)
            self.assertFalse(by_id["antigravity:" + cli_parent]["is_subagent"])
            self.assertIsNone(by_id["antigravity:" + cli_parent]["parent_id"])

            # Pup linked via invoke_subagent gets Role display title and skips internal antigravity-cli cwd
            pup = by_id["antigravity:" + cli_pup]
            self.assertTrue(pup["is_subagent"])
            self.assertEqual(pup["role"], "pup")
            self.assertEqual(pup["parent_id"], "antigravity:" + cli_parent)
            self.assertEqual(pup["display_title"], "Security Reviewer Pup")
            self.assertIn("wolfepack", (pup["cwd"] or "").replace("\\", "/"))
            self.assertNotIn("antigravity-cli", (pup["cwd"] or "").lower())

            # Fallback SYSTEM_MESSAGE Pup also links to cli_parent and extracts a clean label
            sys_pup = by_id["antigravity:" + cli_sys_pup]
            self.assertTrue(sys_pup["is_subagent"])
            self.assertEqual(sys_pup["parent_id"], "antigravity:" + cli_parent)
            self.assertIn("Investigate archive race", sys_pup["label"])

            # read_antigravity_items finds transcript in antigravity-cli/brain/
            meta, _items, _total = _agy_store.read_antigravity_items(cli_pup)
            self.assertEqual(meta["parent_id"], "antigravity:" + cli_parent)
            self.assertEqual(meta["display_title"], "Security Reviewer Pup")

    def test_neon_cli_pup_nests_under_managed_harness_parent_in_list_sessions(self):
        cli_parent = "aaaaaaaa-1111-2222-3333-444444444444"
        cli_pup = "bbbbbbbb-1111-2222-3333-444444444444"

        _write_transcript(self.cli_brain, cli_parent, [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "created_at": "2026-12-18T05:00:00Z", "content": "Bram"},
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "created_at": "2026-12-18T05:01:00Z",
                "model": "gemini-4-neon-high",
                "tool_calls": [{"name": "invoke_subagent", "args": {"Role": "\"Preview Builder Pup\""}}],
            },
            {
                "type": "GENERIC",
                "status": "DONE",
                "created_at": "2026-12-18T05:01:02Z",
                "content": json.dumps({
                    "conversationId": cli_pup,
                    "logAbsoluteUri": "file:///C:/Users/Test/.gemini/antigravity-cli/brain/%s/.system_generated/logs/transcript.jsonl" % cli_pup,
                }),
            },
        ])
        _write_transcript(self.cli_brain, cli_pup, [
            {
                "type": "SYSTEM_MESSAGE",
                "status": "DONE",
                "created_at": "2026-12-18T05:01:05Z",
                "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-18T05:01:05Z sender=%s content=Build preview\n</SYSTEM_MESSAGE>" % cli_parent,
            },
        ])

        harness_bram = {
            "id": "harness:bram-run-1",
            "source": "harness",
            "run_id": "bram-run-1",
            "session_id": None,
            "agy_conversation_id": cli_parent,
            "prior_session_ids": [],
            "parent_session_id": None,
            "parent_id": None,
            "pack_id": "neon",
            "provider_id": "antigravity",
            "sender": "user",
            "role": "beta",
            "label": "Bram",
            "display_title": "Bram",
            "model": "antigravity-pro",
            "resolved_model": "antigravity-pro",
            "cwd": "C:/code/wolfepack",
            "status": "running",
            "started_at": "2026-12-18T05:00:00Z",
            "updated_at": "2026-12-18T05:02:00Z",
            "stats": {"est_cost_usd": 0.0, "is_subscription": True, "is_local": False},
            "uses_claude_model": False,
            "is_subagent": False,
            "alias_ids": [],
        }

        with mock.patch.object(_agy_store, "ANTIGRAVITY_BRAIN_DIR", self.ide_brain), \
             mock.patch.object(_agy_store, "ANTIGRAVITY_CLI_BRAIN_DIR", self.cli_brain), \
             mock.patch.object(_server, "_list_harness_sessions", return_value=[copy.deepcopy(harness_bram)]), \
             mock.patch.object(_server, "_list_claude_sessions", return_value=[]), \
             mock.patch.object(_projects, "load_projects_state", return_value={"projects": [], "thread_projects": {}}), \
             mock.patch.object(_providers, "load_profiles_state", return_value={"profiles": []}), \
             mock.patch.object(_server, "_attach_git_pr", side_effect=lambda s: s), \
             mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
             mock.patch.object(_server, "_read_wolfeden_config", return_value={}), \
             mock.patch.object(_server, "_attach_plan_quota_stats", side_effect=lambda s, **kw: s), \
             mock.patch.object(_server, "_session_billing_info", return_value=("subscription", "Plan")):
            sessions = _server._list_sessions()

        by_id = {s["id"]: s for s in sessions}
        # Parent antigravity transcript deduped into harness:bram-run-1's alias_ids
        self.assertNotIn("antigravity:" + cli_parent, by_id)
        self.assertIn("antigravity:" + cli_parent, by_id["harness:bram-run-1"]["alias_ids"])
        # Pup nests cleanly under harness:bram-run-1!
        self.assertIn("antigravity:" + cli_pup, by_id)
        self.assertEqual(by_id["antigravity:" + cli_pup]["parent_id"], "harness:bram-run-1")
        self.assertEqual(by_id["antigravity:" + cli_pup]["display_title"], "Preview Builder Pup")


class StatusPreviewTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.cfg_path = self.tmp_path / "wolfeden.json"
        self.runs_dir = self.tmp_path / "runs"
        self.cwd = self.tmp_path / "repo"
        self.cwd.mkdir()
        with _server._ALIAS_MAP_LOCK:
            self._prev_alias_map = dict(_server._ALIAS_TO_CANONICAL)
            _server._ALIAS_TO_CANONICAL.clear()

    def tearDown(self):
        with _server._ALIAS_MAP_LOCK:
            _server._ALIAS_TO_CANONICAL.clear()
            _server._ALIAS_TO_CANONICAL.update(self._prev_alias_map)
        self._tmp.cleanup()

    def test_preview_sanitization_ansi_control_newlines_length_cap_and_validation(self):
        h = _FakeHandler()
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "DEMO_MODE", False):
            # ANSI + control chars + newlines collapsed
            dirty = "\x1b[33mAction needed:\x1b[0m\tconfirm\r\n\x00TTL \x1b]0;evil\x07setting\x7f now"
            h._post_session_preview(_encode_seg("harness:prev-1"), {"text": dirty, "kind": "ACTION"})
            self.assertEqual(h.responses[-1][0], 200)
            body = h.responses[-1][1]
            self.assertEqual(body["status_preview"], "Action needed: confirm TTL setting now")
            self.assertEqual(body["status_preview_kind"], "action")
            self.assertTrue(body["status_preview_updated_at"])

            # Length capped at 240 chars
            long_text = "Working: " + ("x" * 350)
            h._post_preview({"thread_id": "harness:prev-1", "text": long_text, "kind": "working"})
            self.assertEqual(h.responses[-1][0], 200)
            self.assertEqual(len(h.responses[-1][1]["status_preview"]), 240)
            self.assertEqual(h.responses[-1][1]["status_preview_kind"], "working")

            # Empty / ANSI-only text clears the preview
            h._post_preview({"thread_id": "harness:prev-1", "text": "\x1b[31m   \n\t \x1b[0m"})
            self.assertEqual(h.responses[-1][0], 200)
            self.assertEqual(h.responses[-1][1]["status_preview"], "")
            self.assertEqual(h.responses[-1][1]["status_preview_kind"], "")
            self.assertIsNone(h.responses[-1][1]["status_preview_updated_at"])
            saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
            self.assertNotIn("harness:prev-1", saved.get("status_previews", {}))

            # Validation failures
            h._post_preview({"thread_id": "harness:prev-1", "text": "ok", "kind": "urgent"})
            self.assertEqual(h.responses[-1][0], 400)
            h._post_preview({"thread_id": "bad id", "text": "ok"})
            self.assertEqual(h.responses[-1][0], 400)
            h._post_preview({"thread_id": "harness:prev-1"})  # missing text
            self.assertEqual(h.responses[-1][0], 400)
            h._post_preview({"thread_id": "harness:prev-1", "text": 12345})
            self.assertEqual(h.responses[-1][0], 400)
            h._post_session_preview(_encode_seg("..bad"), {"text": "ok"})
            self.assertEqual(h.responses[-1][0], 400)

        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "DEMO_MODE", True):
            h._post_preview({"thread_id": "harness:prev-1", "text": "ok"})
            self.assertEqual(h.responses[-1][0], 403)
            h._post_session_preview(_encode_seg("harness:prev-1"), {"text": "ok"})
            self.assertEqual(h.responses[-1][0], 403)

    def test_concurrent_preview_writes_preserve_all_threads(self):
        errors = []
        barrier = threading.Barrier(16)

        def _worker(idx):
            try:
                barrier.wait(timeout=5.0)
                _server._set_thread_preview(
                    "harness:conc-%02d" % idx,
                    "Working: task %02d in flight" % idx,
                    kind="working" if idx % 2 == 0 else "action",
                )
            except Exception as exc:
                errors.append(exc)

        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path):
            threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10.0)

        self.assertEqual(errors, [])
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["status_previews"]), 16)
        for i in range(16):
            entry = saved["status_previews"]["harness:conc-%02d" % i]
            self.assertEqual(entry["text"], "Working: task %02d in flight" % i)

    def test_preview_alias_resolution_on_sessions_and_meta(self):
        _write_harness_run(self.runs_dir, "run-alias-1", self.cwd, agy_conv_id="aaaa1111-2222-3333-4444-555555555555")
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "RUNS_DIR", self.runs_dir), \
             mock.patch.object(_server, "EXTRA_RUNS_DIRS", []):
            _server._set_thread_preview(
                "antigravity:aaaa1111-2222-3333-4444-555555555555",
                "Blocked: awaiting staging token",
                kind="blocked",
            )
            meta, _items, _total = _server._session_items("harness", "run-alias-1", 0)
            self.assertEqual(meta["status_preview"], "Blocked: awaiting staging token")
            self.assertEqual(meta["status_preview_kind"], "blocked")
            self.assertTrue(meta["status_preview_updated_at"])

    def test_sse_events_and_session_stream_push_immediately_on_preview(self):
        # 1. Global /api/events SSE hub pushes instantaneously when _set_thread_preview is called
        shutdown = threading.Event()
        frames = []

        class _EventsCapture(_FakeHandler):
            def __init__(self):
                super().__init__()
                self._buf = b""
                self.connected = threading.Event()
                self.got_preview = threading.Event()

            def _capture_write(self, chunk):
                self._buf += chunk
                while b"\n\n" in self._buf:
                    raw, self._buf = self._buf.split(b"\n\n", 1)
                    text = raw.decode("utf-8", errors="replace")
                    if text.startswith(": connected"):
                        self.connected.set()
                        continue
                    ev_name = None
                    data_obj = None
                    for ln in text.splitlines():
                        if ln.startswith("event: "):
                            ev_name = ln[len("event: "):]
                        elif ln.startswith("data: "):
                            data_obj = json.loads(ln[len("data: "):])
                    if ev_name and data_obj is not None:
                        frames.append((ev_name, data_obj))
                        if ev_name == "preview":
                            self.got_preview.set()

        cap = _EventsCapture()
        cap.wfile = mock.MagicMock()
        cap.wfile.write.side_effect = cap._capture_write

        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "_SHUTDOWN_EVENT", shutdown):
            t = threading.Thread(target=cap._stream_events, daemon=True)
            t.start()
            self.assertTrue(cap.connected.wait(timeout=3.0))

            _server._set_thread_preview("harness:live-sse", "Action needed: approve deploy", kind="action")
            self.assertTrue(cap.got_preview.wait(timeout=2.0))
            shutdown.set()
            _server._SIDEBAR_SSE_HUB.shutdown()
            t.join(timeout=3.0)

        self.assertEqual(len(frames), 1)
        self.assertEqual(frames[0][0], "preview")
        self.assertEqual(frames[0][1]["id"], "harness:live-sse")
        self.assertEqual(frames[0][1]["status_preview"], "Action needed: approve deploy")
        self.assertEqual(frames[0][1]["status_preview_kind"], "action")

        # 2. Per-session /api/sessions/<id>/stream also pushes an items frame when preview changes
        _write_harness_run(self.runs_dir, "sse-prev", self.cwd)
        shutdown2 = threading.Event()
        session_frames = []

        class _SessionCapture(_FakeHandler):
            def __init__(self):
                super().__init__()
                self._buf = b""

            def _capture_write(self, chunk):
                self._buf += chunk
                while b"\n\n" in self._buf:
                    raw, self._buf = self._buf.split(b"\n\n", 1)
                    text = raw.decode("utf-8", errors="replace")
                    if "data: " in text:
                        data_line = next(ln for ln in text.splitlines() if ln.startswith("data: "))
                        session_frames.append(json.loads(data_line[len("data: "):]))

        sc = _SessionCapture()
        sc.wfile = mock.MagicMock()
        sc.wfile.write.side_effect = sc._capture_write
        step = {"n": 0}

        def _fast_sleep(_sec):
            step["n"] += 1
            if step["n"] == 1:
                _server._set_thread_preview("harness:sse-prev", "Done: tests green", kind="done")
            elif step["n"] >= 2:
                shutdown2.set()

        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "RUNS_DIR", self.runs_dir), \
             mock.patch.object(_server, "EXTRA_RUNS_DIRS", []), \
             mock.patch.object(_server, "_SHUTDOWN_EVENT", shutdown2), \
             mock.patch.object(_server.time, "sleep", side_effect=_fast_sleep):
            sc._stream_session(_encode_seg("harness:sse-prev"), "0")

        self.assertEqual(len(session_frames), 2)
        self.assertEqual(session_frames[0]["meta"]["status_preview"], "")
        self.assertEqual(session_frames[1]["meta"]["status_preview"], "Done: tests green")
        self.assertEqual(session_frames[1]["meta"]["status_preview_kind"], "done")

    def test_preview_preserved_across_auto_compact_and_handoff(self):
        _write_harness_run(self.runs_dir, "src-thread", self.cwd)
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "RUNS_DIR", self.runs_dir), \
             mock.patch.object(_server, "EXTRA_RUNS_DIRS", []):
            _server._set_thread_preview("harness:src-thread", "Action needed: pick v1.3 release window", kind="action")

            # Auto-compact operates in-place on the same canonical thread ID
            comp_res = _server._compact_harness_session("src-thread", trigger="auto")
            self.assertEqual(comp_res["id"], "harness:src-thread")
            meta_after_compact, _items, _total = _server._session_items("harness", "src-thread", 0)
            self.assertEqual(meta_after_compact["status_preview"], "Action needed: pick v1.3 release window")
            self.assertEqual(meta_after_compact["status_preview_kind"], "action")

            # Handoff copies status_preview (and custom title / pin) onto the new canonical thread ID
            _server._set_thread_title("harness:src-thread", "Bram · Hearthworks")
            _server._set_thread_pinned("harness:src-thread", True)
            route = {
                "effective_model": "claude-sonnet",
                "resolved_route": "claude-sonnet",
                "transport": "claude_cli",
                "billing_source": "subscription",
                "billing_label": "Plan",
                "fallback_level": 0,
                "warning": "",
                "blocked": False,
                "requires_confirmation": False,
            }
            fake_proc = types.SimpleNamespace(pid=55555)
            with mock.patch.object(_server, "_new_run_id", return_value="handoff-new-1"), \
                 mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
                 mock.patch.object(_providers, "resolve_execution_route", return_value=route), \
                 mock.patch.object(_providers, "session_pack_id", return_value="claude"), \
                 mock.patch.object(_server, "_find_claude_exe", return_value=""), \
                 mock.patch.object(_server, "_write_temp_text", return_value=str(self.runs_dir / "h.tmp")), \
                 mock.patch.object(_server, "_launch_worker", return_value=fake_proc), \
                 mock.patch.object(_projects, "load_projects_state", return_value={"projects": [], "thread_projects": {}}):
                res = _server._execute_handoff(
                    "harness",
                    "src-thread",
                    {"summary": "Continue release prep", "archive_old": True},
                )

            self.assertEqual(res["id"], "harness:handoff-new-1")
            saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["status_previews"]["harness:handoff-new-1"]["text"], "Action needed: pick v1.3 release window")
            self.assertEqual(saved["status_previews"]["harness:handoff-new-1"]["kind"], "action")
            self.assertEqual(saved["custom_titles"]["harness:handoff-new-1"], "Bram · Hearthworks")
            self.assertIn("harness:handoff-new-1", saved["pinned_ids"])
            self.assertIn("harness:src-thread", saved["archived_ids"])
            self.assertNotIn("harness:src-thread", saved["pinned_ids"])

    def test_thread_env_exports_wolfeden_url_and_normalizes_wildcard_hosts(self):
        with mock.patch.object(_server, "_SERVER_HOST", "127.0.0.1"), \
             mock.patch.object(_server, "_SERVER_PORT", 4199):
            env = _server._thread_env("harness:run-env-1")
            self.assertEqual(env["WOLFEDEN_THREAD_ID"], "harness:run-env-1")
            self.assertEqual(env["WOLFEDEN_URL"], "http://127.0.0.1:4199")

        with mock.patch.object(_server, "_SERVER_HOST", "0.0.0.0"), \
             mock.patch.object(_server, "_SERVER_PORT", 4200):
            env = _server._thread_env("harness:run-env-2")
            self.assertEqual(env["WOLFEDEN_URL"], "http://127.0.0.1:4200")

        with mock.patch.object(_server, "_SERVER_HOST", "::1"), \
             mock.patch.object(_server, "_SERVER_PORT", 4100):
            env = _server._thread_env("harness:run-env-3")
            self.assertEqual(env["WOLFEDEN_URL"], "http://[::1]:4100")

    def test_set_preview_cli_script_end_to_end(self):
        received = []

        class _StubHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.path, body))
                resp = json.dumps({
                    "ok": True,
                    "id": body.get("thread_id"),
                    "status_preview": body.get("text", ""),
                    "status_preview_kind": body.get("kind", ""),
                    "status_preview_updated_at": "2026-12-18T06:00:00Z" if body.get("text") else None,
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            script = str(ROOT / "scripts" / "set-preview.py")
            env = dict(os.environ)
            env["WOLFEDEN_THREAD_ID"] = "harness:cli-test-1"
            env["WOLFEDEN_URL"] = "http://127.0.0.1:%d" % port

            proc = subprocess.run(
                [sys.executable, script, "--kind", "action", "Needs decision: pick port 4100 or 4200"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(received[-1][0], "/api/preview")
            self.assertEqual(received[-1][1]["thread_id"], "harness:cli-test-1")
            self.assertEqual(received[-1][1]["kind"], "action")
            self.assertEqual(received[-1][1]["text"], "Needs decision: pick port 4100 or 4200")

            # --clear sends empty text
            proc2 = subprocess.run(
                [sys.executable, script, "--clear", "--quiet"],
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(proc2.returncode, 0, msg=proc2.stderr)
            self.assertEqual(received[-1][1]["text"], "")

            # Missing WOLFEDEN_THREAD_ID fails cleanly with exit code != 0
            env_no_tid = dict(os.environ)
            env_no_tid.pop("WOLFEDEN_THREAD_ID", None)
            env_no_tid["WOLFEDEN_URL"] = "http://127.0.0.1:%d" % port
            proc3 = subprocess.run(
                [sys.executable, script, "Working: hi"],
                env=env_no_tid,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertNotEqual(proc3.returncode, 0)
            self.assertIn("WOLFEDEN_THREAD_ID", proc3.stderr)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=3.0)

    def test_ui_demo_data_visibility_toggle_and_skill_installer(self):
        # 1. Thread Tag Visibility defaults preview ON
        self.assertTrue(_server.DEFAULT_VISIBLE_THREAD_TAGS["preview"])
        self.assertIn("preview", _server.ALLOWED_THREAD_TAG_KEYS)
        cleaned_off = _server._clean_visible_thread_tags({"preview": False})
        self.assertFalse(cleaned_off["preview"])

        # 2. Demo data has realistic previews across action, blocked, working, done
        kinds = {s.get("status_preview_kind") for s in _demo_data.DEMO_SESSIONS}
        self.assertTrue({"action", "blocked", "working", "done"}.issubset(kinds))
        for s in _demo_data.DEMO_SESSIONS:
            self.assertTrue(s.get("status_preview"))
            self.assertTrue(s.get("status_preview_updated_at"))

        # 3. index.html layout, fade mask, amber styling, atomic endpoints, and toggle
        html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('data-thread-tag="preview"', html)
        self.assertIn("mask-image: linear-gradient(to right, #000 76%, transparent 100%)", html)
        self.assertIn("-webkit-mask-image: linear-gradient(to right, #000 76%, transparent 100%)", html)
        self.assertIn(".session-preview.kind-action", html)
        self.assertIn(".session-preview.kind-blocked", html)
        # previewHtml sits strictly between session-row-1 and session-row-2
        idx_r1 = html.index("'<div class=\"session-row-1\">'")
        idx_prev = html.index("previewHtml +", idx_r1)
        idx_r2 = html.index("'<div class=\"session-row-2\">'", idx_r1)
        self.assertLess(idx_r1, idx_prev)
        self.assertLess(idx_prev, idx_r2)
        # Atomic endpoints wired; whole-array saveThreadPrefs removed
        self.assertIn('"/api/sessions/" + encodeURIComponent(id) + "/archive"', html)
        self.assertIn('"/api/sessions/" + encodeURIComponent(id) + "/pin"', html)
        self.assertIn('"/api/sessions/archive"', html)
        self.assertNotIn("function saveThreadPrefs", html)
        self.assertIn('new EventSource("/api/events")', html)

        # 4. Skill file, agent rule pointers, and setup.py installer
        skill_md = ROOT / "skills" / "thread-preview" / "SKILL.md"
        self.assertTrue(skill_md.is_file())
        skill_text = skill_md.read_text(encoding="utf-8")
        self.assertIn("set-preview.py", skill_text)
        self.assertIn("Action needed:", skill_text)
        for doc_rel in ("CLAUDE.md", "agents/wolfe.md", "agents/manager-brief.md", "agents/worker-brief.md"):
            doc_text = (ROOT / doc_rel).read_text(encoding="utf-8")
            self.assertIn("thread-preview", doc_text, msg=doc_rel)

        # setup.install_thread_preview_skill installs cleanly into mocked home
        fake_home = self.tmp_path / "fake-home"
        fake_home.mkdir()
        with mock.patch.object(_setup.Path, "home", return_value=fake_home):
            ok_dry, msg_dry = _setup.install_thread_preview_skill(dry_run=True)
            self.assertTrue(ok_dry, msg=msg_dry)
            ok_real, msg_real = _setup.install_thread_preview_skill(dry_run=False)
            self.assertTrue(ok_real, msg=msg_real)
            installed = fake_home / ".claude" / "skills" / "thread-preview" / "SKILL.md"
            self.assertTrue(installed.is_file())
            self.assertNotIn("<wolfepack-path>", installed.read_text(encoding="utf-8"))
            self.assertIn("scripts/set-preview.py", installed.read_text(encoding="utf-8"))


class ReviewHardeningRegressionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.cfg_path = self.tmp_path / "wolfeden.json"
        self.cwd = self.tmp_path / "repo"
        self.cwd.mkdir(parents=True, exist_ok=True)
        with _server._ALIAS_MAP_LOCK:
            self._saved_aliases = dict(_server._ALIAS_TO_CANONICAL)
            _server._ALIAS_TO_CANONICAL.clear()

    def tearDown(self):
        with _server._ALIAS_MAP_LOCK:
            _server._ALIAS_TO_CANONICAL.clear()
            _server._ALIAS_TO_CANONICAL.update(self._saved_aliases)
        self._tmp.cleanup()

    def test_cold_claude_reply_passes_canonical_thread_id_and_uuid_alias_resolves(self):
        canonical_claude_id = "claude:cHJvai9zZXNzLmpzb25s"
        uuid_sid = "11111111-2222-3333-4444-555555555555"
        with mock.patch.object(_server, "_spawn_detached") as m_spawn, \
             mock.patch.object(_server, "_SERVER_HOST", "127.0.0.1"), \
             mock.patch.object(_server, "_SERVER_PORT", 4188):
            _server._spawn_claude_reply(uuid_sid, str(self.cwd), "C:/tmp/reply.txt", thread_id=canonical_claude_id)
        env = m_spawn.call_args.kwargs["env"]
        self.assertEqual(env["WOLFEDEN_THREAD_ID"], canonical_claude_id)
        self.assertEqual(env["WOLFEDEN_URL"], "http://127.0.0.1:4188")

        # Preview written under claude:<uuid> also resolves onto canonical claude:<encoded> session.
        claude_session = {
            "id": canonical_claude_id,
            "source": "claude",
            "session_id": uuid_sid,
            "prior_session_ids": ["99999999-8888-7777-6666-555555555555"],
            "alias_ids": [],
        }
        previews = {
            "claude:" + uuid_sid: {"text": "Working: cold Claude turn", "kind": "working", "updated_at": "2026-12-18T08:00:00Z"},
        }
        resolved = _server._resolve_preview_for_session(claude_session, previews)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["text"], "Working: cold Claude turn")

    def test_clearing_canonical_id_purges_alias_keyed_preview_preventing_resurrection(self):
        cid = "901d8633-a4cf-44f6-bcc4-a70c39f73c49"
        alias_id = "antigravity:" + cid
        canon_id = "harness:bram-alias-clear"
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path):
            # Step 1: Write preview under alias before alias map knows it.
            _server._set_thread_preview(alias_id, "Action needed: stale alias ask", kind="action")
            disk1 = json.loads(self.cfg_path.read_text(encoding="utf-8"))
            self.assertIn(alias_id, disk1["status_previews"])

            # Step 2: Populate alias map (as _list_sessions does).
            with _server._ALIAS_MAP_LOCK:
                _server._ALIAS_TO_CANONICAL[alias_id] = canon_id

            # Step 3: Clear via canonical ID — MUST purge alias_id too so preview never resurrects.
            res = _server._set_thread_preview(canon_id, "")
            self.assertEqual(res["status_preview"], "")
            disk2 = json.loads(self.cfg_path.read_text(encoding="utf-8"))
            self.assertNotIn(canon_id, disk2["status_previews"])
            self.assertNotIn(alias_id, disk2["status_previews"])

    def test_concurrent_config_reads_and_writes_succeed_without_permission_error(self):
        errors = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    data = _server._read_wolfeden_config()
                    if not isinstance(data, dict):
                        errors.append(RuntimeError("non-dict config"))
                except Exception as exc:
                    errors.append(exc)

        def writer(wid):
            try:
                for j in range(10):
                    _server._set_thread_archived("harness:rw-%d-%d" % (wid, j), True)
            except Exception as exc:
                errors.append(exc)

        # _list_sessions is stubbed to [] so the 40 archive calls exercise the
        # config lock, the readers' unlocked reads and the atomic os.replace
        # under real concurrency, instead of triggering 40 real-disk session
        # scans that dominate runtime and read unrelated project state.
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "_list_sessions", return_value=[]):
            readers = [threading.Thread(target=reader) for _ in range(4)]
            writers = [threading.Thread(target=writer, args=(w,)) for w in range(4)]
            try:
                for r in readers:
                    r.start()
                for w in writers:
                    w.start()
                for w in writers:
                    w.join(timeout=15.0)
            finally:
                # Always stop and join every thread before the patches come
                # off: a writer outliving the test could leak a stray SSE
                # publish or config write into the next test.
                stop.set()
                for r in readers:
                    r.join(timeout=5.0)
                for w in writers:
                    w.join(timeout=30.0)

        self.assertEqual(errors, [])
        for w in writers:
            self.assertFalse(w.is_alive(), "writer thread did not finish before teardown")
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["archived_ids"]), 40)
        self.assertGreaterEqual(saved["prefs_version"], 40)

    def test_prefs_version_pin_alias_batch_cap_and_sse_subscriber_cap(self):
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "DEMO_MODE", False), \
             mock.patch.object(_server, "_list_sessions", return_value=[]):
            r1 = _server._set_thread_archived("harness:pv-1", True)
            r2 = _server._set_thread_pinned("harness:pv-1", True)
            self.assertGreater(r2["prefs_version"], r1["prefs_version"])

            # Pin alias symmetry: unpinning removes alias_ids too.
            self.cfg_path.write_text(
                json.dumps({"pinned_ids": ["harness:pv-2", "antigravity:pv-alias-2"], "prefs_version": r2["prefs_version"]}),
                encoding="utf-8",
            )
            r3 = _server._set_thread_pinned("harness:pv-2", False, alias_ids=["antigravity:pv-alias-2"])
            self.assertEqual(r3["pinned_ids"], [])
            self.assertGreater(r3["prefs_version"], r2["prefs_version"])

            # Batch cap (>500 rejected).
            with self.assertRaises(ValueError):
                _server._set_threads_archived(["harness:b-%d" % i for i in range(501)], True)

            # Legacy POST /api/config publishes prefs SSE + bumps prefs_version.
            hub = _server._SidebarSseHub(max_subscribers=2)
            q1 = hub.subscribe()
            q2 = hub.subscribe()
            self.assertIsNotNone(q1)
            self.assertIsNotNone(q2)
            self.assertIsNone(hub.subscribe())
            try:
                with mock.patch.object(_server, "_SIDEBAR_SSE_HUB", hub):
                    h = _FakeHandler()
                    h._post_config({
                        "archived_ids": ["harness:legacy-1"],
                        "expected_prefs_version": r3["prefs_version"],
                    })
                    self.assertEqual(h.responses[-1][0], 200)
                    ev_name, payload = q1.get(timeout=1.0)
                    self.assertEqual(ev_name, "prefs")
                    self.assertEqual(payload["archived_ids"], ["harness:legacy-1"])
                    self.assertGreater(payload["prefs_version"], r3["prefs_version"])
                    # 3rd subscriber gets 503 on _stream_events.
                    h._stream_events()
                    self.assertEqual(h.responses[-1][0], 503)
            finally:
                hub.unsubscribe(q1)
                hub.unsubscribe(q2)

    def test_legacy_config_pref_lists_require_current_expected_prefs_version(self):
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "DEMO_MODE", False):
            _server._write_wolfeden_config({"archived_ids": ["harness:keep-1"], "pinned_ids": ["harness:keep-2"]})
            cur_ver = _server._read_prefs_version(_server._read_wolfeden_config())
            before = self.cfg_path.read_text(encoding="utf-8")

            hub = _server._SidebarSseHub(max_subscribers=4)
            q = hub.subscribe()
            self.assertIsNotNone(q)
            try:
                with mock.patch.object(_server, "_SIDEBAR_SSE_HUB", hub):
                    # Missing version -> 409 with current server state, no write, no SSE.
                    for bad_payload in (
                        {"archived_ids": ["harness:stale"]},
                        {"pinned_ids": ["harness:stale"]},
                        {"archived_ids": ["harness:stale"], "expected_prefs_version": cur_ver + 1},
                        {"archived_ids": ["harness:stale"], "expected_prefs_version": True},
                        {"archived_ids": ["harness:stale"], "expected_prefs_version": False},
                        {"archived_ids": ["harness:stale"], "expected_prefs_version": "0"},
                        {"archived_ids": ["harness:stale"], "expected_prefs_version": None},
                    ):
                        h = _FakeHandler()
                        h._post_config(dict(bad_payload))
                        self.assertEqual(h.responses[-1][0], 409, bad_payload)
                        body = h.responses[-1][1]
                        self.assertIn("error", body)
                        self.assertEqual(body["archived_ids"], ["harness:keep-1"])
                        self.assertEqual(body["pinned_ids"], ["harness:keep-2"])
                        self.assertEqual(body["prefs_version"], cur_ver)
                        # Untouched on disk and no SSE published.
                        self.assertEqual(self.cfg_path.read_text(encoding="utf-8"), before)
                        with self.assertRaises(Exception):
                            q.get(timeout=0.1)

                    # Matching version -> 200, write, version bump, SSE prefs.
                    h = _FakeHandler()
                    h._post_config({"archived_ids": ["harness:keep-1", "harness:new-3"], "expected_prefs_version": cur_ver})
                    self.assertEqual(h.responses[-1][0], 200)
                    ev_name, payload = q.get(timeout=1.0)
                    self.assertEqual(ev_name, "prefs")
                    self.assertIn("harness:new-3", payload["archived_ids"])
                    self.assertGreater(payload["prefs_version"], cur_ver)

                    # Non-pref config write needs no version and preserves pref lists.
                    after_ver = payload["prefs_version"]
                    h = _FakeHandler()
                    h._post_config({"auto_archive_pups": False})
                    self.assertEqual(h.responses[-1][0], 200)
                    saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
                    self.assertEqual(saved["prefs_version"], after_ver)
                    self.assertIn("harness:new-3", saved["archived_ids"])
                    self.assertEqual(saved["pinned_ids"], ["harness:keep-2"])
            finally:
                hub.unsubscribe(q)

    def test_legacy_config_pref_list_version_recheck_under_lock(self):
        """A version bump between the early guard and the locked write must still 409 (TOCTOU)."""
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path), \
             mock.patch.object(_server, "DEMO_MODE", False):
            _server._write_wolfeden_config({"archived_ids": ["harness:keep-1"]})
            cur_ver = _server._read_prefs_version(_server._read_wolfeden_config())
            before = self.cfg_path.read_text(encoding="utf-8")

            real_read = _server._read_wolfeden_config
            calls = {"n": 0}

            def _read_racing():
                # First read is the early guard (sees cur_ver); every later read reports the
                # version a concurrent writer bumped, as if it won the race in between.
                calls["n"] += 1
                cfg = dict(real_read())
                if calls["n"] >= 2:
                    cfg["prefs_version"] = cur_ver + 1
                return cfg

            hub = _server._SidebarSseHub(max_subscribers=4)
            q = hub.subscribe()
            try:
                with mock.patch.object(_server, "_SIDEBAR_SSE_HUB", hub), \
                     mock.patch.object(_server, "_read_wolfeden_config", side_effect=_read_racing):
                    h = _FakeHandler()
                    h._post_config({"archived_ids": ["harness:stale"], "expected_prefs_version": cur_ver})
                    self.assertEqual(h.responses[-1][0], 409)
                    self.assertEqual(h.responses[-1][1]["prefs_version"], cur_ver + 1)
                    self.assertEqual(h.responses[-1][1]["archived_ids"], ["harness:keep-1"])
                    with self.assertRaises(Exception):
                        q.get(timeout=0.1)
            finally:
                hub.unsubscribe(q)

            # The stale payload never reached disk and the version was not bumped.
            saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
            self.assertNotIn("harness:stale", saved["archived_ids"])
            self.assertEqual(saved["archived_ids"], ["harness:keep-1"])
            self.assertEqual(self.cfg_path.read_text(encoding="utf-8"), before)

    def test_archive_pin_canonical_alias_consistency(self):
        canon = "harness:canon-1"
        alias = "antigravity:canon-1"
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path):
            with _server._ALIAS_MAP_LOCK:
                _server._ALIAS_TO_CANONICAL[alias] = canon
            try:
                # Archiving via the alias stores the canonical id, once.
                res = _server._set_thread_archived(alias, True)
                self.assertEqual(res["id"], canon)
                self.assertEqual(res["archived_ids"], [canon])

                # Archiving the canonical id with the alias listed adds no duplicate slot.
                res = _server._set_thread_archived(canon, True, alias_ids=[alias])
                self.assertEqual(res["archived_ids"], [canon])

                # A stale alias entry left on disk is folded into the canonical id.
                _server._write_wolfeden_config({"archived_ids": [alias]})
                res = _server._set_thread_archived(canon, True)
                self.assertEqual(res["archived_ids"], [canon])

                # Unarchiving via the alias clears the canonical entry too.
                res = _server._set_thread_archived(alias, False)
                self.assertEqual(res["archived_ids"], [])
                # Unarchiving via the canonical id clears an alias-keyed entry too.
                _server._write_wolfeden_config({"archived_ids": [alias]})
                res = _server._set_thread_archived(canon, False)
                self.assertEqual(res["archived_ids"], [])

                # Pinning mirrors the same canonical/alias normalization.
                res = _server._set_thread_pinned(alias, True)
                self.assertEqual(res["id"], canon)
                self.assertEqual(res["pinned_ids"], [canon])
                res = _server._set_thread_pinned(canon, True, alias_ids=[alias])
                self.assertEqual(res["pinned_ids"], [canon])
                res = _server._set_thread_pinned(alias, False)
                self.assertEqual(res["pinned_ids"], [])

                # Batch archive canonicalizes alias ids and drops stale alias entries.
                _server._write_wolfeden_config({"archived_ids": [alias]})
                res = _server._set_threads_archived([alias, canon], True)
                self.assertEqual(res["updated_ids"], [canon])
                self.assertEqual(res["archived_ids"], [canon])
            finally:
                with _server._ALIAS_MAP_LOCK:
                    _server._ALIAS_TO_CANONICAL.pop(alias, None)

    def test_antigravity_multi_root_dedup_and_three_node_cycle_rejection(self):
        ide_brain = self.tmp_path / "ide_brain"
        cli_brain = self.tmp_path / "cli_brain"
        ide_brain.mkdir()
        cli_brain.mkdir()

        dup_cid = "11111111-aaaa-bbbb-cccc-111111111111"
        stale_child = "22222222-aaaa-bbbb-cccc-222222222222"
        fresh_child = "33333333-aaaa-bbbb-cccc-333333333333"

        # Older IDE copy claims stale_child; newer CLI copy claims fresh_child.
        _write_transcript(ide_brain, dup_cid, [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "created_at": "2026-12-18T01:00:00Z", "content": "Old"},
            {"type": "GENERIC", "status": "DONE", "created_at": "2026-12-18T01:01:00Z",
             "content": json.dumps({"conversationId": stale_child, "logAbsoluteUri": "file:///old"})},
        ], mtime=1700000100)
        _write_transcript(cli_brain, dup_cid, [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "created_at": "2026-12-18T02:00:00Z", "content": "New"},
            {"type": "GENERIC", "status": "DONE", "created_at": "2026-12-18T02:01:00Z",
             "content": json.dumps({"conversationId": fresh_child, "logAbsoluteUri": "file:///new"})},
        ], mtime=1700000200)
        _write_transcript(cli_brain, stale_child, [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "created_at": "2026-12-18T01:02:00Z", "content": "Stale"},
        ])
        _write_transcript(cli_brain, fresh_child, [
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "status": "DONE", "created_at": "2026-12-18T02:02:00Z", "content": "Fresh"},
        ])

        # 3-node cycle via SYSTEM_MESSAGE sender: A -> B -> C -> A
        ca = "aaaaaaaa-0000-0000-0000-000000000001"
        cb = "bbbbbbbb-0000-0000-0000-000000000002"
        cc = "cccccccc-0000-0000-0000-000000000003"
        _write_transcript(cli_brain, ca, [
            {"type": "SYSTEM_MESSAGE", "status": "DONE", "created_at": "2026-12-18T03:00:00Z",
             "content": "[Message] sender=%s content=Cycle A" % cb},
        ])
        _write_transcript(cli_brain, cb, [
            {"type": "SYSTEM_MESSAGE", "status": "DONE", "created_at": "2026-12-18T03:00:01Z",
             "content": "[Message] sender=%s content=Cycle B" % cc},
        ])
        _write_transcript(cli_brain, cc, [
            {"type": "SYSTEM_MESSAGE", "status": "DONE", "created_at": "2026-12-18T03:00:02Z",
             "content": "[Message] sender=%s content=Cycle C" % ca},
        ])

        with mock.patch.object(_agy_store, "ANTIGRAVITY_BRAIN_DIR", ide_brain), \
             mock.patch.object(_agy_store, "ANTIGRAVITY_CLI_BRAIN_DIR", cli_brain):
            sessions = _agy_store.list_antigravity_sessions(limit=50, include_desktop=True)
            by_id = {s["id"]: s for s in sessions}
            # Stale child from superseded IDE copy must NOT be parented to dup_cid.
            self.assertIsNone(by_id["antigravity:" + stale_child]["parent_id"])
            self.assertEqual(by_id["antigravity:" + fresh_child]["parent_id"], "antigravity:" + dup_cid)
            # 3-node cycle must be broken cleanly (at least one node has parent_id None, no loop).
            for start in (ca, cb, cc):
                seen = set()
                cur = "antigravity:" + start
                while cur:
                    self.assertNotIn(cur, seen)
                    seen.add(cur)
                    cur = by_id[cur]["parent_id"]
            # read_antigravity_items must agree with cycle rejection for the broken node.
            broken = [c for c in (ca, cb, cc) if by_id["antigravity:" + c]["parent_id"] is None]
            self.assertEqual(len(broken), 1)
            meta_b, _items_b, _tot_b = _agy_store.read_antigravity_items(broken[0])
            self.assertIsNone(meta_b["parent_id"])

    def test_preview_500_cap_bidi_stripping_and_set_preview_url_hardening(self):
        # Bidi/format controls stripped from preview text.
        bidi = "Action needed:\u202e evil\u2066 text\ufeff ok"
        self.assertEqual(_server._sanitize_preview_text(bidi), "Action needed: evil text ok")

        # 500-entry eviction cap preserves the newest preview.
        seed = {
            "harness:old-%04d" % i: {
                "text": "Old %d" % i,
                "kind": "working",
                "updated_at": "2026-01-01T00:%02d:%02dZ" % (i // 60, i % 60),
            }
            for i in range(500)
        }
        self.cfg_path.write_text(json.dumps({"status_previews": seed}), encoding="utf-8")
        with mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path):
            _server._set_thread_preview("harness:brand-new", "Done: 501st preview", kind="done")
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))["status_previews"]
        self.assertEqual(len(saved), 500)
        self.assertIn("harness:brand-new", saved)
        self.assertNotIn("harness:old-0000", saved)

        # set-preview.py rejects query, fragment, userinfo, and whitespace in --url.
        spec = importlib.util.spec_from_file_location("set_preview_mod", str(ROOT / "scripts" / "set-preview.py"))
        sp_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sp_mod)
        for bad_url in (
            "http://127.0.0.1:4100?x=1",
            "http://127.0.0.1:4100#frag",
            "http://user:pass@127.0.0.1:4100",
            "http://127.0.0.1:4100\nHost: evil",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                sp_mod.normalize_base_url(bad_url)


if __name__ == "__main__":
    unittest.main()
