"""Hermetic tests for Fast Pup -> Beta escalation: the `blocked` run status and
`blocker_summary` preview fallback, the parent-escalation hook behind `POST /api/preview`
and blocked status transitions, plus the WolfeDen UI, docs, skill and packrun.ps1 contracts.

No live sockets, no subprocesses: every escalation delivery is mocked and every state
path points into the per-test sandbox.
"""

from __future__ import annotations

import contextlib
import datetime
import importlib.util
import json
import pathlib
import queue
import re
import sys
import tempfile
import threading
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

import server as _server  # noqa: E402

SKILL_DIR = ROOT / "skills" / "delegate-worker"
SKILL_MD = SKILL_DIR / "SKILL.md"
AGENTS_TEMPLATE = ROOT / "templates" / "antigravity-plugin-AGENTS.md"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
PACKRUN_PS1 = ROOT / "packages" / "packrun" / "packrun.ps1"

_CHILD_SESSION_ID = "11111111-2222-3333-4444-555555555555"
_PARENT_RUN_ID = "beta-parent-1"
_CHILD_RUN_ID = "pup-child-1"


def _quote(seg):
    return urllib.parse.quote(seg, safe="")


def _iso_offset(seconds=0):
    return _server._iso(_server._utcnow() + datetime.timedelta(seconds=seconds))


def _write_harness_run(runs_dir, run_id, cwd, **overrides):
    """Write a harness run meta/events pair into ``runs_dir``; return the meta dict."""
    runs_dir.mkdir(parents=True, exist_ok=True)
    meta = {
        "run_id": run_id,
        "label": overrides.get("label") or ("Test Thread " + run_id),
        "role": overrides.get("role", "pup"),
        "model": "glm",
        "cwd": str(cwd),
        "status": overrides.get("status", "running"),
        "session_id": overrides.get("session_id", _CHILD_SESSION_ID),
        "started_at": "2026-12-18T05:00:00Z",
        "updated_at": overrides.get("updated_at") or "2026-12-18T05:05:00Z",
    }
    for key in ("parent_id", "parent_session_id", "blocker_summary"):
        if key in overrides:
            meta[key] = overrides[key]
    (runs_dir / ("%s.meta.json" % run_id)).write_text(
        json.dumps(meta, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    (runs_dir / ("%s.events.jsonl" % run_id)).write_text("", encoding="utf-8", newline="\n")
    return meta


def _append_assistant_reply(runs_dir, run_id, text):
    """Append one assistant event so the run has a last_assistant_snippet."""
    with (runs_dir / ("%s.events.jsonl" % run_id)).open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}) + "\n")
    _server._harness_snippet_cache.clear()


class _FakeHandler(_server.WolfeDenHandler):
    """Handler whose response sink is a list instead of a live socket."""

    def __init__(self):
        self.responses = []
        self.headers = {}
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


def _load_sync_skills():
    spec = importlib.util.spec_from_file_location(
        "sync_skills_mod_escalation", ROOT / "scripts" / "sync-skills.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _EscalationTestCase(unittest.TestCase):
    """Shared sandbox: temp config + runs dir, clean alias map and escalation state."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = pathlib.Path(self._tmp.name)
        self.cfg_path = self.tmp_path / "wolfeden.json"
        self.runs_dir = self.tmp_path / "runs"
        self.cwd = self.tmp_path / "repo"
        self.cwd.mkdir(parents=True, exist_ok=True)
        self._saved_aliases = None
        self._stack = None
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        if self._stack is not None:
            self._stack.close()
        if self._saved_aliases is not None:
            with _server._ALIAS_MAP_LOCK:
                _server._ALIAS_TO_CANONICAL.clear()
                _server._ALIAS_TO_CANONICAL.update(self._saved_aliases)
        _server._reset_escalation_state()
        _server._harness_snippet_cache.clear()
        self._tmp.cleanup()

    def _sandbox(self):
        """Patch this test's config/runs paths and clear shared escalation + alias state."""
        if self._saved_aliases is None:
            with _server._ALIAS_MAP_LOCK:
                self._saved_aliases = dict(_server._ALIAS_TO_CANONICAL)
        with _server._ALIAS_MAP_LOCK:
            _server._ALIAS_TO_CANONICAL.clear()
        _server._reset_escalation_state()
        _server._harness_snippet_cache.clear()
        stack = contextlib.ExitStack()
        self._stack = stack
        stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.cfg_path))
        stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        return stack

    def _seed_parent(self, **overrides):
        params = {
            "status": "running",
            "role": "beta",
            "session_id": None,
            "label": "Beta Parent",
        }
        params.update(overrides)
        return _write_harness_run(
            self.runs_dir,
            _PARENT_RUN_ID,
            self.cwd,
            **params,
        )

    def _seed_blocked_child(self, **overrides):
        return _write_harness_run(
            self.runs_dir,
            _CHILD_RUN_ID,
            self.cwd,
            status="blocked",
            parent_id=_PARENT_RUN_ID,
            blocker_summary="Blocker: pytest-cov is not installed",
            **overrides,
        )


# ---------------------------------------------------------------------------
# 1. WolfeDen `blocked` status & `blocker_summary` preview fallback
# ---------------------------------------------------------------------------


class BlockedStatusAndPreviewFallbackTests(_EscalationTestCase):
    def test_enrich_harness_entry_surfaces_blocked_status_and_sanitized_summary(self):
        dirty = "\x1b[33mBlocker:\x1b[0m missing\t`pytest`\r\ncov dependency ‮" + ("x" * 400)
        _write_harness_run(
            self.runs_dir, _CHILD_RUN_ID, self.cwd, status="blocked", blocker_summary=dirty
        )
        with self._sandbox():
            entry = _server._enrich_harness_entry(
                json.loads((self.runs_dir / ("%s.meta.json" % _CHILD_RUN_ID)).read_text(encoding="utf-8")),
                _CHILD_RUN_ID,
            )

        self.assertEqual(entry["status"], "blocked")
        summary = entry["blocker_summary"]
        self.assertTrue(summary)
        self.assertNotIn("\x1b", summary)
        self.assertNotIn("\n", summary)
        self.assertNotIn("‮", summary)
        self.assertIn("Blocker: missing `pytest` cov dependency", summary)
        self.assertLessEqual(len(summary), _server.MAX_PREVIEW_LEN)

    def test_enrich_harness_entry_without_blocker_summary_yields_empty_string(self):
        _write_harness_run(self.runs_dir, "pup-plain", self.cwd, status="done")
        with self._sandbox():
            entry = _server._enrich_harness_entry(
                json.loads((self.runs_dir / "pup-plain.meta.json").read_text(encoding="utf-8")),
                "pup-plain",
            )
        self.assertEqual(entry["blocker_summary"], "")

    def test_session_items_prefers_blocker_summary_over_assistant_snippet(self):
        _write_harness_run(
            self.runs_dir,
            _CHILD_RUN_ID,
            self.cwd,
            status="blocked",
            blocker_summary="Blocker: pytest-cov is not installed",
        )
        _append_assistant_reply(self.runs_dir, _CHILD_RUN_ID, "Trying the fix once more.")

        with self._sandbox():
            meta, _items, _total = _server._session_items("harness", _CHILD_RUN_ID, 0)

            self.assertEqual(meta["status"], "blocked")
            self.assertEqual(meta["status_preview"], "Blocker: pytest-cov is not installed")
            self.assertEqual(meta["status_preview_kind"], "blocked")
            self.assertTrue(meta["status_preview_is_fallback"])
            self.assertEqual(meta["status_preview_updated_at"], meta["updated_at"])
            # The assistant snippet existed but was deliberately not chosen.
            self.assertTrue(meta.get("last_assistant_snippet"))

    def test_session_items_explicit_preview_wins_then_clears_back_to_blocker(self):
        _write_harness_run(
            self.runs_dir,
            _CHILD_RUN_ID,
            self.cwd,
            status="blocked",
            blocker_summary="Blocker: pytest-cov is not installed",
        )
        thread_id = "harness:%s" % _CHILD_RUN_ID
        with self._sandbox():
            _server._set_thread_preview(
                thread_id, "Action needed: approve the extra test dependency", kind="action"
            )
            meta, _i, _t = _server._session_items("harness", _CHILD_RUN_ID, 0)
            self.assertEqual(meta["status_preview"], "Action needed: approve the extra test dependency")
            self.assertEqual(meta["status_preview_kind"], "action")
            self.assertFalse(meta["status_preview_is_fallback"])

            _server._set_thread_preview(thread_id, "")
            meta2, _i2, _t2 = _server._session_items("harness", _CHILD_RUN_ID, 0)
            self.assertEqual(meta2["status_preview"], "Blocker: pytest-cov is not installed")
            self.assertEqual(meta2["status_preview_kind"], "blocked")
            self.assertTrue(meta2["status_preview_is_fallback"])

    def test_session_items_uses_snippet_when_no_blocker_summary(self):
        _write_harness_run(self.runs_dir, "pup-done", self.cwd, status="done")
        _append_assistant_reply(self.runs_dir, "pup-done", "All tests green.")
        with self._sandbox():
            meta, _items, _total = _server._session_items("harness", "pup-done", 0)
        self.assertEqual(meta["status_preview_kind"], "snippet")
        self.assertTrue(meta["status_preview_is_fallback"])

    def _list_sessions(self):
        with mock.patch.object(_server, "_list_claude_sessions", return_value=[]), \
             mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[]), \
             mock.patch.object(_server, "_attach_git_pr", side_effect=lambda s: s), \
             mock.patch.object(_server, "_compute_spend_guard", return_value={}), \
             mock.patch.object(_server, "_attach_plan_quota_stats", side_effect=lambda s, **kw: s):
            return _server._list_sessions()

    def test_list_sessions_falls_back_to_blocker_summary(self):
        self._seed_parent()
        self._seed_blocked_child()
        with self._sandbox():
            by_id = {s["id"]: s for s in self._list_sessions()}

        child = by_id["harness:" + _CHILD_RUN_ID]
        self.assertEqual(child["status"], "blocked")
        self.assertEqual(child["status_preview"], "Blocker: pytest-cov is not installed")
        self.assertEqual(child["status_preview_kind"], "blocked")
        self.assertTrue(child["status_preview_is_fallback"])
        self.assertFalse(by_id["harness:" + _PARENT_RUN_ID]["status_preview_is_fallback"])

    def test_list_sessions_explicit_preview_beats_blocker_summary(self):
        self._seed_parent()
        self._seed_blocked_child()
        with self._sandbox():
            _server._set_thread_preview(
                "harness:" + _CHILD_RUN_ID, "Working: answered, resuming the Pup", kind="working"
            )
            by_id = {s["id"]: s for s in self._list_sessions()}

        child = by_id["harness:" + _CHILD_RUN_ID]
        self.assertEqual(child["status_preview"], "Working: answered, resuming the Pup")
        self.assertEqual(child["status_preview_kind"], "working")
        self.assertFalse(child["status_preview_is_fallback"])


# ---------------------------------------------------------------------------
# 2. Parent escalation hook (`POST /api/preview` + status transitions)
# ---------------------------------------------------------------------------


class ParentEscalationTests(_EscalationTestCase):
    def _drain(self, q, timeout=2.0):
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            return None

    def test_escalation_resolves_parent_publishes_sse_and_delivers_with_resume_hint(self):
        self._seed_parent()
        self._seed_blocked_child()
        hub = _server._SidebarSseHub(max_subscribers=4)
        sub = hub.subscribe()
        self.addCleanup(hub.unsubscribe, sub)
        expected_hint = "howl run --resume %s --run-id %s" % (_CHILD_SESSION_ID, _CHILD_RUN_ID)

        with self._sandbox(), \
             mock.patch.object(_server, "_SIDEBAR_SSE_HUB", hub), \
             mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            res = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID, async_dispatch=False
            )
            self.assertIsNotNone(res)
            self.assertTrue(res["escalated"])
            self.assertFalse(res["deduped"])
            self.assertEqual(res["parent_id"], "harness:" + _PARENT_RUN_ID)
            self.assertTrue(res["delivered"])

            event = res["event"]
            self.assertEqual(event["child_id"], "harness:" + _CHILD_RUN_ID)
            self.assertEqual(event["parent_id"], "harness:" + _PARENT_RUN_ID)
            self.assertEqual(event["reason"], "blocked")
            self.assertEqual(event["summary"], "Blocker: pytest-cov is not installed")
            self.assertEqual(event["resume_hint"], expected_hint)
            self.assertTrue(event["timestamp"])

            self.assertEqual(deliver.call_count, 1)
            parent_tid, message_text, payload = deliver.call_args.args
            self.assertEqual(parent_tid, "harness:" + _PARENT_RUN_ID)
            self.assertIn("[Blocked Escalation]", message_text)
            self.assertIn("Blocker: pytest-cov is not installed", message_text)
            self.assertIn("Resume with: " + expected_hint, message_text)
            self.assertEqual(payload, event)

        ev = self._drain(sub)
        self.assertIsNotNone(ev, "no SSE escalation event was published")
        ev_name, frame = ev
        self.assertEqual(ev_name, "escalation")
        self.assertEqual(frame["child_id"], "harness:" + _CHILD_RUN_ID)
        self.assertEqual(frame["parent_id"], "harness:" + _PARENT_RUN_ID)
        self.assertEqual(frame["resume_hint"], expected_hint)
        self.assertIsNone(self._drain(sub, timeout=0.1), "more than one escalation event was published")

    def test_escalation_omits_resume_hint_for_non_harness_child(self):
        self._seed_parent()
        self._seed_blocked_child()
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            res = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID,
                child_meta={
                    "id": "harness:" + _CHILD_RUN_ID,
                    "parent_id": "harness:" + _PARENT_RUN_ID,
                    "role": "pup",
                    "blocker_summary": "Blocker: no session id",
                    "source": "harness",
                },
                async_dispatch=False,
            )
        self.assertEqual(res["event"]["resume_hint"], "")
        self.assertNotIn("Resume with:", deliver.call_args.args[1])

    def test_escalation_resolves_parent_via_parent_session_id(self):
        parent_session_uuid = "99999999-8888-7777-6666-555555555555"
        self._seed_parent(session_id=parent_session_uuid)
        _write_harness_run(
            self.runs_dir,
            _CHILD_RUN_ID,
            self.cwd,
            status="blocked",
            session_id=_CHILD_SESSION_ID,
            parent_session_id=parent_session_uuid,
            blocker_summary="Blocker: ambiguous requirement",
        )
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            with _server._ALIAS_MAP_LOCK:
                _server._ALIAS_TO_CANONICAL["claude:" + parent_session_uuid] = "harness:" + _PARENT_RUN_ID
            res = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID, async_dispatch=False
            )
        self.assertIsNotNone(res)
        self.assertTrue(res["escalated"])
        self.assertEqual(res["parent_id"], "harness:" + _PARENT_RUN_ID)
        self.assertTrue(deliver.called)

    def test_self_loop_parent_and_top_level_thread_never_escalate(self):
        # A run that names itself as its own parent (enrich nulls the self-reference).
        _write_harness_run(
            self.runs_dir,
            _CHILD_RUN_ID,
            self.cwd,
            status="blocked",
            parent_id=_CHILD_RUN_ID,
            blocker_summary="Blocker: self-referential parent",
        )
        with self._sandbox(), \
             mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver, \
             mock.patch.object(_server, "_SIDEBAR_SSE_HUB") as hub:
            self.assertIsNone(
                _server._escalate_blocked_child_to_parent("harness:" + _CHILD_RUN_ID, async_dispatch=False)
            )
            self.assertEqual(deliver.call_count, 0)
            self.assertEqual(hub.publish.call_count, 0)

        # A top-level thread with no parent link at all.
        _write_harness_run(
            self.runs_dir,
            _CHILD_RUN_ID,
            self.cwd,
            status="blocked",
            blocker_summary="Blocker: nobody to escalate to",
        )
        with self._sandbox(), \
             mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver2, \
             mock.patch.object(_server, "_SIDEBAR_SSE_HUB") as hub2:
            self.assertIsNone(
                _server._escalate_blocked_child_to_parent("harness:" + _CHILD_RUN_ID, async_dispatch=False)
            )
            self.assertEqual(deliver2.call_count, 0)
            self.assertEqual(hub2.publish.call_count, 0)

    def test_dedupe_suppresses_repeat_of_same_key_but_allows_new_summary(self):
        self._seed_parent()
        self._seed_blocked_child()
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            first = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID,
                summary="Blocker: pytest-cov is not installed",
                reason="blocked",
                async_dispatch=False,
            )
            second = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID,
                summary="Blocker: pytest-cov is not installed",
                reason="blocked",
                async_dispatch=False,
            )
            third = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID,
                summary="Blocker: the requirements file moved",
                reason="blocked",
                async_dispatch=False,
            )

        self.assertTrue(first["escalated"])
        self.assertFalse(first.get("deduped", False))
        self.assertFalse(second["escalated"])
        self.assertTrue(second["deduped"])
        self.assertEqual(second["parent_id"], "harness:" + _PARENT_RUN_ID)
        self.assertNotIn("event", second)
        self.assertTrue(third["escalated"])
        # Only the two genuinely distinct blockers were delivered.
        self.assertEqual(deliver.call_count, 2)

    def test_dedupe_is_scoped_per_reason(self):
        self._seed_parent()
        self._seed_blocked_child()
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            blocked = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID, summary="Same text", reason="blocked", async_dispatch=False
            )
            needs_input = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID, summary="Same text", reason="needs_input", async_dispatch=False
            )
        self.assertTrue(blocked["escalated"])
        self.assertTrue(needs_input["escalated"])
        self.assertEqual(deliver.call_count, 2)

    def test_unknown_child_and_blank_id_return_none_without_delivery(self):
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            self.assertIsNone(_server._escalate_blocked_child_to_parent("harness:no-such-run", async_dispatch=False))
            self.assertIsNone(_server._escalate_blocked_child_to_parent("", async_dispatch=False))
            self.assertIsNone(_server._escalate_blocked_child_to_parent(None, async_dispatch=False))
        self.assertEqual(deliver.call_count, 0)

    def test_post_preview_escalates_only_for_blocked_kind(self):
        self._seed_parent()
        self._seed_blocked_child()
        with self._sandbox(), \
             mock.patch.object(_server, "_escalate_blocked_child_to_parent") as escalate, \
             mock.patch.object(_server, "_SIDEBAR_SSE_HUB"):
            h = _FakeHandler()
            h._post_preview(
                {
                    "thread_id": "harness:" + _CHILD_RUN_ID,
                    "text": "Working: retrying the failing test",
                    "kind": "working",
                }
            )
            self.assertEqual(h.responses[-1][0], 200)
            self.assertEqual(escalate.call_count, 0, "a working preview must not escalate")

            h._post_preview(
                {
                    "thread_id": "harness:" + _CHILD_RUN_ID,
                    "text": "Blocked: waiting on the Beta's answer",
                    "kind": "blocked",
                }
            )
            self.assertEqual(h.responses[-1][0], 200)
            self.assertEqual(escalate.call_count, 1)
            self.assertEqual(escalate.call_args.args[0], "harness:" + _CHILD_RUN_ID)
            self.assertEqual(escalate.call_args.args[1], "Blocked: waiting on the Beta's answer")
            self.assertEqual(escalate.call_args.kwargs["reason"], "preview_blocked")

    def test_post_session_preview_blocked_kind_escalates_on_the_dispatch_thread(self):
        self._seed_parent()
        self._seed_blocked_child()
        captured = {}
        seen = threading.Event()

        def _fake_deliver(parent_tid, message_text, event_payload=None):
            captured["parent_tid"] = parent_tid
            captured["message"] = message_text
            captured["event"] = event_payload
            seen.set()
            return True, ""

        with self._sandbox(), \
             mock.patch.object(_server, "_deliver_parent_escalation", side_effect=_fake_deliver):
            h = _FakeHandler()
            h._post_session_preview(
                _quote("harness:" + _CHILD_RUN_ID),
                {"text": "Blocked: needs the Beta's call", "kind": "blocked"},
            )
            self.assertEqual(h.responses[-1][0], 200)
            self.assertTrue(seen.wait(timeout=3.0), "the escalation dispatch thread never delivered")

        self.assertEqual(captured["parent_tid"], "harness:" + _PARENT_RUN_ID)
        self.assertIn("Blocked: needs the Beta's call", captured["message"])
        self.assertEqual(captured["event"]["reason"], "preview_blocked")

    def test_observe_blocked_status_transition_fires_on_running_to_blocked(self):
        self._seed_parent()
        self._seed_blocked_child()
        session = {
            "id": "harness:" + _CHILD_RUN_ID,
            "status": "blocked",
            "blocker_summary": "Blocker: pytest-cov is not installed",
            "updated_at": _iso_offset(),
            "source": "harness",
            "session_id": _CHILD_SESSION_ID,
            "run_id": _CHILD_RUN_ID,
            "parent_id": "harness:" + _PARENT_RUN_ID,
        }
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            res = _server._observe_blocked_status_transition(
                session, prev_status="running", async_dispatch=False
            )
        self.assertIsNotNone(res)
        self.assertTrue(res["escalated"])
        self.assertEqual(res["event"]["reason"], "blocked")
        self.assertTrue(deliver.called)

    def test_observe_blocked_status_transition_fires_on_running_to_needs_input(self):
        self._seed_parent()
        self._seed_blocked_child()
        session = {
            "id": "harness:" + _CHILD_RUN_ID,
            "status": "needs_input",
            "blocker_summary": "Blocker: which config key should I use?",
            "updated_at": _iso_offset(),
            "source": "harness",
            "session_id": _CHILD_SESSION_ID,
            "run_id": _CHILD_RUN_ID,
            "parent_id": "harness:" + _PARENT_RUN_ID,
        }
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            res = _server._observe_blocked_status_transition(
                session, prev_status="running", async_dispatch=False
            )
        self.assertIsNotNone(res)
        self.assertEqual(res["event"]["reason"], "needs_input")
        self.assertTrue(deliver.called)

    def test_observe_blocked_status_transition_fires_once_on_fresh_newly_observed_run(self):
        self._seed_parent()
        self._seed_blocked_child()
        session = {
            "id": "harness:" + _CHILD_RUN_ID,
            "status": "blocked",
            "blocker_summary": "Blocker: pytest-cov is not installed",
            "updated_at": _iso_offset(seconds=-10),
            "source": "harness",
            "session_id": _CHILD_SESSION_ID,
            "run_id": _CHILD_RUN_ID,
            "parent_id": "harness:" + _PARENT_RUN_ID,
        }
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            first = _server._observe_blocked_status_transition(session, async_dispatch=False)
            self.assertIsNotNone(first)
            self.assertTrue(first["escalated"])
            # Already known to be blocked -> never re-escalate.
            self.assertIsNone(_server._observe_blocked_status_transition(session, async_dispatch=False))
            # An explicit previous status of "blocked" is a no-op too.
            self.assertIsNone(
                _server._observe_blocked_status_transition(session, prev_status="blocked", async_dispatch=False)
            )
        self.assertEqual(deliver.call_count, 1)

    def test_observe_blocked_status_transition_skips_stale_blocked_run(self):
        self._seed_parent()
        self._seed_blocked_child()
        stale = {
            "id": "harness:" + _CHILD_RUN_ID,
            "status": "blocked",
            "blocker_summary": "Blocker: long-forgotten failure",
            "updated_at": "2025-01-01T00:00:00Z",
            "source": "harness",
            "session_id": _CHILD_SESSION_ID,
            "run_id": _CHILD_RUN_ID,
            "parent_id": "harness:" + _PARENT_RUN_ID,
        }
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            self.assertIsNone(_server._observe_blocked_status_transition(stale, async_dispatch=False))
        self.assertEqual(deliver.call_count, 0)

    def test_observe_blocked_status_transition_ignores_non_blocked_and_bad_input(self):
        self._seed_parent()
        self._seed_blocked_child()
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            self.assertIsNone(_server._observe_blocked_status_transition(None))
            self.assertIsNone(_server._observe_blocked_status_transition("not a dict"))
            self.assertIsNone(_server._observe_blocked_status_transition({"status": "blocked"}))
            self.assertIsNone(
                _server._observe_blocked_status_transition(
                    {"id": "harness:" + _CHILD_RUN_ID, "status": "running"}, prev_status="blocked"
                )
            )
        self.assertEqual(deliver.call_count, 0)

    def test_observe_records_status_without_escalating_when_not_blocked(self):
        """A running observation is remembered, so the later blocked tick is a real transition."""
        self._seed_parent()
        self._seed_blocked_child()
        running = {"id": "harness:" + _CHILD_RUN_ID, "status": "running", "updated_at": _iso_offset()}
        blocked = dict(running, status="blocked", blocker_summary="Blocker: pytest-cov is not installed",
                       parent_id="harness:" + _PARENT_RUN_ID)
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")) as deliver:
            self.assertIsNone(_server._observe_blocked_status_transition(running, async_dispatch=False))
            res = _server._observe_blocked_status_transition(blocked, async_dispatch=False)
        self.assertIsNotNone(res)
        self.assertTrue(res["escalated"])
        self.assertEqual(deliver.call_count, 1)

    def test_reset_escalation_state_clears_dedupe_and_known_statuses(self):
        self._seed_parent()
        self._seed_blocked_child()
        with self._sandbox(), mock.patch.object(_server, "_deliver_parent_escalation", return_value=(True, "")):
            first = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID, reason="blocked", async_dispatch=False
            )
            second = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID, reason="blocked", async_dispatch=False
            )
            self.assertTrue(first["escalated"])
            self.assertTrue(second["deduped"])
            _server._reset_escalation_state()
            third = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID, reason="blocked", async_dispatch=False
            )
        self.assertTrue(third["escalated"])

    def test_async_dispatch_returns_immediately_and_still_delivers(self):
        self._seed_parent()
        self._seed_blocked_child()
        seen = __import__("threading").Event()
        with self._sandbox(), \
             mock.patch.object(_server, "_deliver_parent_escalation", side_effect=lambda *a, **k: seen.set() or (True, "")):
            res = _server._escalate_blocked_child_to_parent(
                "harness:" + _CHILD_RUN_ID, async_dispatch=True
            )
            self.assertTrue(res["escalated"])
            self.assertTrue(res["async"])
            self.assertTrue(seen.wait(timeout=3.0), "the async dispatch thread never delivered")


# ---------------------------------------------------------------------------
# 3. WolfeDen UI contract (`packages/wolfeden/index.html`)
# ---------------------------------------------------------------------------


class WolfeDenUiContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")

    def test_blocked_status_styling_hooks_exist(self):
        html = self.html
        self.assertIn(".status-dot.partial, .status-dot.blocked, .status-dot.needs_input", html)
        self.assertIn(".status-pill.partial, .status-pill.blocked, .status-pill.needs_input", html)
        self.assertIn(".status-badge-partial, .status-badge-blocked", html)

    def test_blocked_badge_renders_with_blocked_label_and_needs_input_variant(self):
        html = self.html
        self.assertIn("status-badge-blocked", html)
        self.assertIn('"Blocked"', html)
        self.assertIn("needs_input", html)
        self.assertIn("Blocked · Needs input", html)
        self.assertIn('s.status === "blocked" || s.status === "needs_input"', html)

    def test_blocker_summary_drives_titles_and_preview_fallbacks(self):
        html = self.html
        self.assertIn("s.blocker_summary", html)
        self.assertIn("meta.blocker_summary", html)
        self.assertIn("Blocked — waiting on parent/user input", html)

    def test_escalation_sse_listener_is_wired(self):
        self.assertIn('src.addEventListener("escalation"', self.html)


# ---------------------------------------------------------------------------
# 4. Docs, skill & packrun.ps1 contracts
# ---------------------------------------------------------------------------


class DelegateWorkerSkillContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = SKILL_MD.read_bytes()
        cls.text = cls.raw.decode("utf-8")

    def test_skill_is_utf8_without_bom_and_lf_only(self):
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "SKILL.md must not carry a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "SKILL.md must use LF line endings")

    def test_skill_passes_the_canonical_validator(self):
        mod = _load_sync_skills()
        self.assertEqual(mod.validate_skill_dir(SKILL_DIR), [])

    def test_skill_documents_the_stop_early_blocked_resume_loop(self):
        text = self.text
        self.assertIn("## Stop-Early `STATUS: BLOCKED` + `--resume` Loop", text)
        self.assertIn("STATUS: BLOCKED", text)
        self.assertIn("Done so far:", text)
        self.assertIn("Blocker:", text)
        self.assertIn("Question for Beta:", text)
        self.assertIn("blocker_summary", text)
        self.assertIn("howl run", text)
        self.assertIn("--resume", text)
        self.assertIn("--run-id", text)
        # The loop is documented above the "After the Pup Returns" wrap-up section.
        self.assertLess(text.index("## Stop-Early"), text.index("## After the Pup Returns"))

    def test_after_the_pup_returns_covers_blocked_alongside_partial_and_failed(self):
        tail = self.text[self.text.index("## After the Pup Returns"):]
        self.assertIn("`partial`", tail)
        self.assertIn("`blocked`", tail)
        self.assertIn("`failed`", tail)
        self.assertIn("intentional stop-early escalation", tail)


class AntigravityAgentsTemplateContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = AGENTS_TEMPLATE.read_bytes()
        cls.text = cls.raw.decode("utf-8")

    def test_template_is_utf8_without_bom_and_lf_only(self):
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"), "AGENTS.md template must not carry a BOM")
        self.assertNotIn(b"\r\n", self.raw, "AGENTS.md template must use LF line endings")

    def test_template_appends_an_unnumbered_fast_escalation_section(self):
        text = self.text
        self.assertIn("## Fast Escalation (No Wheel-Spinning)", text)
        self.assertIn("STATUS: BLOCKED", text)
        self.assertIn("--resume", text)
        self.assertIn("--kind blocked", text)
        self.assertIn("Done so far:", text)
        self.assertIn("Blocker:", text)
        self.assertIn("Question for Beta:", text)
        # Rule #1 survives the append.
        self.assertIn("Alphas Delegate", text)
        # The new heading is unnumbered so a branch adding Rules #4/#5 merges cleanly.
        self.assertNotRegex(text, r"(?m)^## \d+\.\s+Fast Escalation")
        self.assertLess(text.index("## Fast Escalation"), len(text))

    def test_fast_escalation_section_uses_the_wolfepack_path_placeholder(self):
        section = self.text[self.text.index("## Fast Escalation"):]
        self.assertIn("python <wolfepack-path>/scripts/set-preview.py --kind blocked", section)
        self.assertIn("howl run --resume", section)


class PackrunGuardrailContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = PACKRUN_PS1.read_bytes()
        cls.text = cls.raw.decode("utf-8-sig")

    def test_packrun_documents_the_blocked_guardrail_and_summary_extraction(self):
        text = self.text
        self.assertIn("[HEADLESS PUP GUARDRAIL:", text)
        self.assertIn("STATUS: BLOCKED", text)
        self.assertIn("Done so far:", text)
        self.assertIn("Blocker:", text)
        self.assertIn("Question for Beta:", text)
        self.assertIn("function Get-BlockedSummary", text)
        self.assertIn("blocker_summary", text)

    def test_packrun_marks_blocked_runs_and_keeps_exit_code_zero(self):
        text = self.text
        self.assertIn('$meta["status"] = "blocked"', text)
        self.assertIn('$meta["blocker_summary"] = $blockedSummary', text)
        # The blocked classification is separate from the failed one.
        self.assertRegex(
            text,
            re.escape('$meta["status"] = "blocked"')
            + r"[\s\S]{0,200}?" + re.escape("$meta.Remove(\"blocker_summary\")"),
        )


if __name__ == "__main__":
    unittest.main()
