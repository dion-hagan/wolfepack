#!/usr/bin/env python3
"""Track 1 M4 test suite: asynchronous parent auto-wake (non-blocking Alpha turns).

Covers the server-side auto-wake that lets an Alpha end its turn immediately while a
Beta/Pup runs in parallel, and be woken with a structured ``[Beta Completed]`` callback
when the child reaches any terminal or waiting state.

Every test is hermetic: all WolfeDen/Bridge/Council/Provider state lives in a
``TemporaryDirectory`` and nothing under ``~/.claude``, ``~/.wolfepack``, ``~/.gemini``
or ``~/.codex`` is read or written.

Sections:
1. Default-ON wake for pre-existing Claude Alphas, pre-existing Harness Alphas and
   newly launched Alphas, on both the launch and the reply path.
2. Opt-out (``notify_parent_on_done=False``) and non-boolean validation (400).
3. Every terminal/waiting trigger state, the historical-run guard, and the
   dead-cold-worker guard.
4. De-duplication across repeat calls, a simulated server restart and turn 2.
5. Non-blocking busy-parent queuing, deferred delivery and busy-race re-queueing.
6. Safety guards: self-parent, missing parent, archived parent, non-Alpha parent,
   and the anti-cascade callback loop guard.
7. Transport finish paths: Claude warm worker, provider thread, Antigravity CLI, stop.
8. Standing rules (Rules #1, #4, #5) and `scripts/sync-skills.py` fan-out.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import types
import unittest
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import antigravity_store as _agy_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

CLAUDE_UUID = "11111111-2222-3333-4444-555555555555"
OLD_TS = "2026-12-01T00:00:00.000Z"
FIN_TS = "2026-12-18T09:30:00.000Z"
FIN_TS_2 = "2026-12-18T11:45:00.000Z"

TERMINAL_STATES = ("done", "error", "failed", "partial", "stopped", "needs_input")

ROUTE = {
    "effective_model": "claude-sonnet",
    "resolved_route": "Anthropic/claude-sonnet",
    "transport": "claude_cli",
    "billing_source": "subscription",
    "billing_label": "Max Plan",
    "fallback_level": 0,
    "warning": "",
    "blocked": False,
    "requires_confirmation": False,
}


def _write_json(path, data):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def _write_events(runs_dir, run_id, events):
    path = pathlib.Path(runs_dir) / ("%s.events.jsonl" % run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(ev, ensure_ascii=False) for ev in events]
    path.write_text(("\n".join(lines) + "\n") if lines else "", encoding="utf-8", newline="\n")
    return path


def _assistant_event(text, model="claude-sonnet"):
    return {
        "type": "assistant",
        "timestamp": FIN_TS,
        "session_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "message": {
            "id": "msg_test",
            "model": model,
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    }


def _load_sync_skills():
    spec = importlib.util.spec_from_file_location(
        "sync_skills_parent_wake_test", ROOT / "scripts" / "sync-skills.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _FakeHandler(_server.WolfeDenHandler):
    """Handler whose response sink is a list instead of a live socket."""

    def __init__(self, headers=None):
        self.headers = dict(headers or {})
        if headers is None:
            # wp-h9q.2 fail-closed auth gate: a bare request is not the human
            # owner, so default to the live human session header (same fix as
            # a874312 for test_alpha_standing_rules.py).
            self.headers.setdefault(_server.HUMAN_SESSION_HEADER, _server.get_human_session_token())
        self.responses = []

    def _json(self, status, payload):
        self.responses.append((status, payload))


def _wait_for(predicate, timeout=8.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class _ParentWakeTestBase(unittest.TestCase):
    """Hermetic base: every path/env var is redirected into a TemporaryDirectory."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.claude_projects = self.root / "claude-projects"
        self.claude_projects.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.root / "repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        self.pdir = self.root / "projects"
        self.index_path = self.root / "wolfeden-projects.json"
        self.bridge_log = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(
            self.alphas_path,
            {"alphas": [{"handle": "wolfe", "name": "Wolfe", "gender": "he/him",
                         "traits": ["direct"], "model": "claude-opus"}]},
        )

        self.prev_name_map = dict(_server._SESSION_NAME_MAP)
        self.warm_send = mock.Mock(return_value=None)

        self._stack = contextlib.ExitStack()
        stack = self._stack.enter_context
        stack(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        stack(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        stack(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.bridge_log))
        stack(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        stack(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        stack(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        # Never the real ~/.claude/projects: only this run's isolated transcript root.
        stack(mock.patch.object(_server, "PROJECTS_DIR", self.claude_projects))
        stack(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        stack(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        stack(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        stack(mock.patch.object(_server, "DEMO_MODE", False))
        stack(mock.patch.object(_server, "_router_profiles_dirs", return_value=[]))
        stack(mock.patch.object(_agy_store, "list_antigravity_sessions", return_value=[]))
        # Collaborators that only add noise/cost and are not under test.
        stack(mock.patch.object(_server, "_compute_spend_guard", return_value={}))
        stack(mock.patch.object(_server, "_attach_git_pr", side_effect=lambda s: s))
        stack(mock.patch.object(_server, "_attach_plan_quota_stats", side_effect=lambda s, **kw: s))
        stack(mock.patch.object(_server, "_session_billing_info", return_value=("subscription", "Plan")))
        stack(mock.patch.object(_server, "_git_branch_for", return_value=(None, "")))
        stack(mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None))
        stack(mock.patch.object(_server, "_record_launch_event", return_value=None))
        stack(mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None))
        stack(mock.patch.object(_providers, "load_profiles_state", return_value={"profiles": []}))
        stack(mock.patch.object(_providers, "resolve_execution_route", return_value=dict(ROUTE)))
        # No warm worker may ever start a real process from these tests.
        stack(mock.patch.object(_server._WARM_POOL, "send_message", new=self.warm_send))
        stack(mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
                "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log),
                "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                "WOLFEDEN_PROJECTS_DIRS": "",
            },
        ))

        self._reset_caches()
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()

    def tearDown(self):
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()
        _server._ACTIVE_CLAUDE_PROCS.clear()
        _server._SESSION_NAME_MAP = self.prev_name_map
        self._reset_caches()
        self._stack.close()
        self._tmp.cleanup()

    def _reset_caches(self):
        _server._roots_cache["roots"] = []
        _server._roots_cache["at"] = 0.0
        _server._walk_cache["files"] = []
        _server._walk_cache["at"] = 0.0
        _server._scan_cache.clear()
        _server._harness_snippet_cache.clear()
        # The _list_sessions() TTL cache and the worktree-runs cache are
        # module-global: clear them in setUp AND tearDown so neither this
        # class's sandbox state nor an earlier test's scan leaks across.
        reset_server_caches()

    # ------------------------------------------------------------------ helpers

    def _harness_meta(self, run_id, *, role, label=None, status="done", parent_id=None,
                      parent_session_id=None, finish=FIN_TS, cwd=None, **extra):
        meta = {
            "run_id": run_id,
            "label": label or run_id,
            "role": role,
            "model": "claude-sonnet",
            "requested_model": "claude-sonnet",
            "resolved_model": "Anthropic/claude-sonnet",
            "transport": "claude_cli",
            "billing_source": "subscription",
            "billing_label": "Max Plan",
            "cwd": str(cwd or self.repo_dir),
            "permission_mode": "acceptEdits",
            "effort": "high",
            "status": status,
            "pid": None,
            "started_at": OLD_TS,
            "updated_at": OLD_TS,
            "finished_at": finish if status != "running" else None,
            "session_id": str(uuid.uuid4()),
            "parent_id": parent_id,
            "parent_session_id": parent_session_id,
        }
        meta.update(extra)
        _write_json(self.runs_dir / ("%s.meta.json" % run_id), meta)
        return meta

    def _alpha(self, run_id="alpha-old", **extra):
        """A pre-existing Harness Alpha with no notify fields at all."""
        return self._harness_meta(run_id, role="alpha", label="Wolfe", **extra)

    def _beta(self, run_id="beta-old", **extra):
        """A pre-existing Harness Beta with no `notify_parent_on_done` field."""
        extra.setdefault("notify_armed", True)
        extra.setdefault("turn_seq", 1)
        return self._harness_meta(run_id, role="beta", label="Beta 2b: write tests", **extra)

    def _pup(self, run_id="pup-old", **extra):
        return self._harness_meta(run_id, role="pup", label="Pup: fix bug", **extra)

    def _claude_alpha(self, session_uuid=CLAUDE_UUID, *, title="Wolfe", cwd=None):
        """Write a real Claude Code transcript into the isolated projects root."""
        rel = "%s.jsonl" % session_uuid
        path = self.claude_projects / rel
        lines = [
            {"type": "custom-title", "customTitle": title, "sessionId": session_uuid,
             "cwd": str(cwd or self.repo_dir), "timestamp": OLD_TS},
            {"type": "user", "sessionId": session_uuid, "cwd": str(cwd or self.repo_dir),
             "timestamp": OLD_TS, "message": {"role": "user", "content": "Lead the pack."}},
            {"type": "assistant", "sessionId": session_uuid, "cwd": str(cwd or self.repo_dir),
             "timestamp": FIN_TS,
             "message": {"id": "m1", "model": "claude-opus", "stop_reason": "end_turn",
                         "content": [{"type": "text", "text": "Standing by."}],
                         "usage": {"input_tokens": 5, "output_tokens": 2}}},
        ]
        path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8", newline="\n")
        sid = "claude:%s" % _server.encode_transcript_id(rel, None)
        return sid, path

    def _messages(self):
        """Every callback body handed to the (mocked) warm pool, in call order."""
        out = []
        for call in self.warm_send.call_args_list:
            if "prompt_text" in call.kwargs:
                out.append(call.kwargs["prompt_text"])
            elif len(call.args) >= 5:
                out.append(call.args[4])
            elif len(call.args) >= 1 and isinstance(call.args[0], str) and "\n" in call.args[0]:
                out.append(call.args[0])
            else:
                out.append("")
        return out

    def _finish(self, run_id, *, status="done", finished_at=FIN_TS, extra=None):
        meta_path = self.runs_dir / ("%s.meta.json" % run_id)
        meta = _read_json(meta_path)
        meta["status"] = status
        meta["finished_at"] = finished_at
        meta["updated_at"] = finished_at
        if extra:
            meta.update(extra)
        _write_json(meta_path, meta)
        return meta

    def _config(self, updates):
        cfg = _read_json(self.config_path)
        cfg.update(updates)
        _write_json(self.config_path, cfg)
        return cfg

    def _outbox_path(self):
        """The durable callback outbox document under the patched state dir."""
        return self.pdir / "callback-outbox.json"

    def _outbox_records(self):
        path = self._outbox_path()
        if not path.is_file():
            return {}
        return _read_json(path)

    def _age_outbox_claims(self, stale="2020-01-01T00:00:00.000Z"):
        """Age every live claim past the wiring TTL so the next replay reclaims
        it (simulates a drainer that crashed between delivery and ack)."""
        path = self._outbox_path()
        doc = _read_json(path)
        changed = False
        for rec in (doc.get("records") or {}).values():
            if rec.get("state") == "delivering":
                rec["claimed_at"] = stale
                changed = True
        if changed:
            _write_json(path, doc)


class TestDefaultOnWakeOnLaunchAndReply(_ParentWakeTestBase):
    """Requirement 1: default-ON wake for existing and new Alphas, on launch and reply."""

    def test_pre_existing_claude_alpha_is_woken_by_default_after_beta_launch(self):
        claude_sid, _ = self._claude_alpha()

        with mock.patch.object(_server, "_launch_worker",
                               return_value=types.SimpleNamespace(pid=4242)):
            status, resp = _server._execute_launch({
                "model": "claude-sonnet",
                "cwd": str(self.repo_dir),
                "permission_mode": "acceptEdits",
                "effort": "",
                "prompt": "Build the report page",
                "label": "Beta build",
                "tier": "beta",
                "parent_id": claude_sid,
            })
        self.assertEqual(status, 202, resp)
        run_id = resp["run_id"]
        seeded = _read_json(self.runs_dir / ("%s.meta.json" % run_id))
        self.assertIsNone(seeded["notify_parent_on_done"])
        self.assertTrue(seeded["notify_armed"], "default-ON: a Beta child arms the wake")
        self.assertEqual(seeded["parent_id"], claude_sid)
        self.warm_send.reset_mock()

        self._finish(run_id)
        result = _server._maybe_notify_parent_on_child_done(run_id)

        self.assertTrue(result["notified"], result)
        self.assertEqual(result["parent_id"], claude_sid)
        self.assertTrue(result["delivered"], result)
        self.assertEqual(self.warm_send.call_count, 1)
        text = self._messages()[0]
        self.assertIn("[Beta Completed]", text)
        self.assertIn("Beta build", text)
        self.assertIn("harness:%s" % run_id, text)
        self.assertIn("- Status: done", text)

    def test_pre_existing_harness_alpha_is_woken_after_beta_reply(self):
        self._alpha("alpha-old")
        self._beta("beta-old", parent_id="harness:alpha-old")
        mp = self.runs_dir / "beta-old.meta.json"
        raw_pre = _read_json(mp)
        raw_pre.pop("notify_armed", None)
        raw_pre.pop("notify_parent_on_done", None)
        _write_json(mp, raw_pre)
        before = _read_json(mp)
        self.assertNotIn("notify_parent_on_done", before)
        self.assertNotIn("notify_armed", before)

        handler = _FakeHandler()
        handler._post_reply("harness:beta-old", {"message": "Turn 2 please"})
        self.assertEqual([r[0] for r in handler.responses], [202], handler.responses)

        armed = _read_json(self.runs_dir / "beta-old.meta.json")
        self.assertEqual(armed["turn_seq"], 2)
        self.assertTrue(armed["notify_armed"])
        self.assertEqual(armed["last_turn_sender"], "user")
        self.assertNotIn("notify_parent_on_done", armed)

        self._finish("beta-old", finished_at=FIN_TS_2)
        result = _server._maybe_notify_parent_on_child_done("beta-old")
        self.assertTrue(result["notified"], result)
        self.assertEqual(result["parent_id"], "harness:alpha-old")
        self.assertTrue(self.warm_send.called)
        self.assertIn("[Beta Completed]", self._messages()[-1])

    def test_newly_launched_harness_alpha_is_woken_by_default(self):
        with mock.patch.object(_server, "_launch_worker",
                               return_value=types.SimpleNamespace(pid=4242)):
            status, alpha_resp = _server._execute_launch({
                "model": "claude-sonnet",
                "cwd": str(self.repo_dir),
                "permission_mode": "acceptEdits",
                "prompt": "Lead the new pack",
                "label": "Kestrel",
                "tier": "alpha",
            }, skip_alpha_upsert=True)
            self.assertEqual(status, 202, alpha_resp)
            alpha_id = alpha_resp["id"]

            status2, beta_resp = _server._execute_launch({
                "model": "claude-sonnet",
                "cwd": str(self.repo_dir),
                "permission_mode": "acceptEdits",
                "prompt": "Ship the fix",
                "label": "Beta for new Alpha",
                "tier": "beta",
                "parent_id": alpha_id,
            })
        self.assertEqual(status2, 202, beta_resp)
        run_id = beta_resp["run_id"]
        # Mark the newly launched Alpha idle (its initial turn completed) before Beta finishes.
        self._finish(alpha_resp["run_id"])
        self._finish(run_id)
        self.warm_send.reset_mock()

        result = _server._maybe_notify_parent_on_child_done(run_id)
        self.assertTrue(result["notified"], result)
        self.assertEqual(result["parent_id"], alpha_id)
        self.assertTrue(result["delivered"], result)
        self.assertEqual(self.warm_send.call_count, 1)
        self.assertIn("[Beta Completed]", self._messages()[-1])

    def test_callback_formatting_includes_preview_status_duration_and_snippet(self):
        run_id = "beta-fmt"
        self._alpha("alpha-fmt")
        self._beta(run_id, parent_id="harness:alpha-fmt", duration_s=12.4)
        _write_events(self.runs_dir, run_id, [
            _assistant_event("## Done\nShipped the report page and 137 tests are green."),
        ])
        self._config({"status_previews": {
            "harness:%s" % run_id: {"text": "Working: writing the report tests",
                                    "kind": "working", "updated_at": OLD_TS},
        }})

        result = _server._maybe_notify_parent_on_child_done(run_id)
        self.assertTrue(result["notified"], result)
        text = self._messages()[-1]

        self.assertTrue(text.startswith("[Beta Completed]"))
        self.assertIn("Beta 2b: write tests", text)
        self.assertIn("harness:%s" % run_id, text)
        self.assertIn("- Status: done", text)
        self.assertIn("- Duration: 12.4s", text)
        self.assertIn("- Preview: [working] Working: writing the report tests", text)
        self.assertIn("- Summary: Done Shipped the report page and 137 tests are green.", text)

        # The events line is normalised to the Beta Callback sender, never a human.
        item = _server._normalize_harness_event({
            "type": "harness_user", "sender": "beta_callback",
            "text": text, "timestamp": FIN_TS,
        })[0]
        self.assertEqual(item["sender"], "Beta Callback")
        self.assertEqual(item["sender_type"], "beta_callback")
        self.assertFalse(item["explicit_human"])
        self.assertEqual(item["kind"], "user")

    def test_long_assistant_snippet_is_capped_cleanly_in_the_callback(self):
        long_text = ("alpha beta gamma delta epsilon " * 60).strip()
        self.assertGreater(len(long_text), 1500)
        child = {
            "run_id": "beta-long",
            "id": "harness:beta-long",
            "label": "Beta long output",
            "role": "beta",
            "status": "done",
            "duration_s": 3.0,
            "last_assistant_snippet": long_text,
        }
        text = _server._format_beta_completed_callback(child, cfg={})

        summary = [ln for ln in text.split("\n") if ln.startswith("- Summary: ")][0]
        body = summary[len("- Summary: "):]
        self.assertLessEqual(len(body), _server._PARENT_WAKE_SNIPPET_CAP)
        self.assertEqual(_server._PARENT_WAKE_SNIPPET_CAP, 600)
        self.assertLess(len(text), 900, "the whole callback stays compact")
        self.assertNotIn(long_text, text)


class TestOptOutAndValidation(_ParentWakeTestBase):
    """Requirement 2: explicit opt-out on launch/reply and non-boolean rejection."""

    def test_launch_opt_out_records_flags_and_never_wakes_parent(self):
        self._alpha("alpha-opt")
        with mock.patch.object(_server, "_launch_worker",
                               return_value=types.SimpleNamespace(pid=4242)):
            status, resp = _server._execute_launch({
                "model": "claude-sonnet",
                "cwd": str(self.repo_dir),
                "permission_mode": "acceptEdits",
                "prompt": "Quiet job",
                "label": "Silent Beta",
                "tier": "beta",
                "parent_id": "harness:alpha-opt",
                "notify_parent_on_done": False,
            })
        self.assertEqual(status, 202, resp)
        run_id = resp["run_id"]
        meta = _read_json(self.runs_dir / ("%s.meta.json" % run_id))
        self.assertIs(meta["notify_parent_on_done"], False)
        self.assertIs(meta["notify_armed"], False)

        self._finish(run_id)
        self.warm_send.reset_mock()
        result = _server._maybe_notify_parent_on_child_done(run_id, observed_running=True)
        self.assertFalse(result["notified"], result)
        self.assertEqual(result["reason"], "opted_out")
        self.assertEqual(self.warm_send.call_count, 0)

    def test_reply_opt_out_disarms_an_existing_beta(self):
        self._alpha("alpha-reply-opt")
        self._beta("beta-reply-opt", parent_id="harness:alpha-reply-opt")

        handler = _FakeHandler()
        handler._post_reply("harness:beta-reply-opt",
                            {"message": "Do it silently", "notify_parent_on_done": False})
        self.assertEqual(handler.responses[0][0], 202, handler.responses)

        meta = _read_json(self.runs_dir / "beta-reply-opt.meta.json")
        self.assertIs(meta["notify_parent_on_done"], False)
        self.assertFalse(meta["notify_armed"])

        self._finish("beta-reply-opt", finished_at=FIN_TS_2)
        self.warm_send.reset_mock()
        result = _server._maybe_notify_parent_on_child_done("beta-reply-opt", observed_running=True)
        self.assertFalse(result["notified"], result)
        self.assertEqual(result["reason"], "opted_out")
        self.assertEqual(self.warm_send.call_count, 0)

    def test_non_boolean_notify_flag_is_rejected_on_launch_and_reply(self):
        self._alpha("alpha-bad")
        self._beta("beta-bad", parent_id="harness:alpha-bad")

        status, resp = _server._execute_launch({
            "model": "claude-sonnet",
            "cwd": str(self.repo_dir),
            "permission_mode": "acceptEdits",
            "prompt": "Bad flag",
            "tier": "beta",
            "notify_parent_on_done": "yes",
        })
        self.assertEqual(status, 400, resp)
        self.assertEqual(resp["error"], "notify_parent_on_done must be a boolean")

        handler = _FakeHandler()
        handler._post_reply("harness:beta-bad",
                            {"message": "hello", "notify_parent_on_done": "yes"})
        self.assertEqual(handler.responses[0][0], 400, handler.responses)
        self.assertEqual(handler.responses[0][1]["error"],
                         "notify_parent_on_done must be a boolean")
        self.assertEqual(self.warm_send.call_count, 0)


class TestTriggerStatesAndHistoricalGuard(_ParentWakeTestBase):
    """Requirement 3: every trigger state, the historical-run guard, the dead-worker guard."""

    def test_every_terminal_and_waiting_state_wakes_the_parent(self):
        self._alpha("alpha-states")
        for state in TERMINAL_STATES:
            with self.subTest(state=state):
                self.warm_send.reset_mock()
                run_id = "beta-%s" % state
                self._beta(run_id, parent_id="harness:alpha-states", status=state)
                result = _server._maybe_notify_parent_on_child_done(run_id)
                self.assertTrue(result["notified"], (state, result))
                self.assertTrue(result["delivered"], (state, result))
                text = self._messages()[-1]
                self.assertIn("[Beta Completed]", text)
                self.assertIn("- Status: %s" % state, text)

    def test_historical_terminal_run_is_never_notified_retroactively(self):
        self._alpha("alpha-hist")
        self._alpha("alpha-hist-2")
        # A run that finished before this server ever saw it running: no arm, no observation.
        self._harness_meta("beta-ancient", role="beta", label="Old Beta",
                           parent_id="harness:alpha-hist", status="done", finish=OLD_TS)

        _server._scan_child_completions_and_drain_once()

        meta = _read_json(self.runs_dir / "beta-ancient.meta.json")
        self.assertEqual(meta["status"], "done")
        self.assertIsNone(meta.get("notified_turn_seq"))
        self.assertIsNone(meta.get("last_notified_finished_at"))
        self.assertEqual(self.warm_send.call_count, 0)

    def test_cold_worker_whose_pid_died_is_marked_stopped_and_wakes_the_parent(self):
        self._alpha("alpha-dead")
        self._beta("beta-dead", parent_id="harness:alpha-dead", status="running", notify_armed=True)
        # A cold worker with no PID is dead on arrival.
        meta = _read_json(self.runs_dir / "beta-dead.meta.json")
        meta["pid"] = None
        meta["finished_at"] = None
        _write_json(self.runs_dir / "beta-dead.meta.json", meta)

        _server._scan_child_completions_and_drain_once()

        after = _read_json(self.runs_dir / "beta-dead.meta.json")
        self.assertEqual(after["status"], "stopped")
        self.assertTrue(after["finished_at"])
        self.assertTrue(self.warm_send.called)
        self.assertIn("[Beta Completed]", self._messages()[-1])


class TestDeduplication(_ParentWakeTestBase):
    """Requirement 4: one callback per finished turn, across repeats and restarts."""

    def test_repeat_calls_and_scans_deliver_exactly_once(self):
        self._alpha("alpha-dedup")
        self._beta("beta-dedup", parent_id="harness:alpha-dedup")

        first = _server._maybe_notify_parent_on_child_done("beta-dedup")
        self.assertTrue(first["notified"], first)
        for _ in range(2):
            again = _server._maybe_notify_parent_on_child_done("beta-dedup")
            self.assertFalse(again["notified"], again)
            self.assertEqual(again["reason"], "duplicate")
        _server._scan_child_completions_and_drain_once()

        self.assertEqual(self.warm_send.call_count, 1)
        meta = _read_json(self.runs_dir / "beta-dedup.meta.json")
        self.assertEqual(meta["notified_turn_seq"], 1)
        self.assertEqual(meta["last_notified_finished_at"], FIN_TS)
        self.assertFalse(meta["notify_armed"])

    def test_persisted_stamps_survive_a_server_restart(self):
        self._alpha("alpha-restart")
        self._beta("beta-restart", parent_id="harness:alpha-restart")
        self.assertTrue(_server._maybe_notify_parent_on_child_done("beta-restart")["notified"])
        self.assertEqual(self.warm_send.call_count, 1)

        # Simulate a restart: every in-memory parent-wake collection is dropped.
        _server._reset_parent_wake_state()
        again = _server._maybe_notify_parent_on_child_done("beta-restart", observed_running=True)

        self.assertFalse(again["notified"], again)
        self.assertEqual(again["reason"], "duplicate")
        self.assertEqual(self.warm_send.call_count, 1)
        meta = _read_json(self.runs_dir / "beta-restart.meta.json")
        self.assertEqual(meta["notified_turn_seq"], 1)
        self.assertEqual(meta["last_notified_finished_at"], FIN_TS)

    def test_turn_two_notifies_once_and_deduplicates_its_own_repeats(self):
        self._alpha("alpha-t2")
        self._beta("beta-t2", parent_id="harness:alpha-t2")
        self.assertTrue(_server._maybe_notify_parent_on_child_done("beta-t2")["notified"])

        handler = _FakeHandler()
        handler._post_reply("harness:beta-t2", {"message": "Turn two"})
        self.assertEqual(handler.responses[0][0], 202, handler.responses)
        self._finish("beta-t2", finished_at=FIN_TS_2)

        turn2 = _server._maybe_notify_parent_on_child_done("beta-t2")
        self.assertTrue(turn2["notified"], turn2)
        repeat = _server._maybe_notify_parent_on_child_done("beta-t2")
        self.assertFalse(repeat["notified"], repeat)
        self.assertEqual(repeat["reason"], "duplicate")

        callbacks = [m for m in self._messages() if "[Beta Completed]" in m]
        self.assertEqual(len(callbacks), 2, "one callback per finished turn")
        meta = _read_json(self.runs_dir / "beta-t2.meta.json")
        self.assertEqual(meta["notified_turn_seq"], 2)
        self.assertEqual(meta["last_notified_finished_at"], FIN_TS_2)
        self.assertIn("[Beta Completed]", self._messages()[-1])


class TestBusyParentQueuing(_ParentWakeTestBase):
    """Requirement 5: a busy Alpha never blocks the child; delivery is deferred."""

    def test_busy_parent_holds_durable_then_watcher_delivers_when_idle(self):
        parent_id = "harness:alpha-busy"
        self._alpha("alpha-busy")
        self._beta("beta-queue", parent_id=parent_id)

        with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
            result = _server._maybe_notify_parent_on_child_done("beta-queue")
            self.assertTrue(result["notified"], result)
            self.assertFalse(result["delivered"], result)
            # M3b: a busy child callback is held DURABLY in the callback
            # outbox, not the in-memory parent-wake queue (which now serves
            # only the non-child sources), so a restart can never lose it.
            self.assertEqual(result["queued"], 1)
            self.assertEqual(1, len(self._outbox_records().get("records", {})))
            self.assertEqual(0, len(_server._PARENT_WAKE_QUEUES.get(parent_id) or ()))
            self.assertEqual(self.warm_send.call_count, 0)

            # Replay while the parent is still busy: stays durable, not delivered.
            _server._scan_child_completions_and_drain_once()
            self.assertEqual(self.warm_send.call_count, 0)

        # Idle: the watcher replay claims with fresh evidence and delivers once.
        _server._scan_child_completions_and_drain_once()
        self.assertEqual(1, self.warm_send.call_count)
        self.assertIn("[Beta Completed]", self._messages()[-1])
        recs = self._outbox_records().get("records", {})
        self.assertEqual(next(iter(recs.values()))["state"], "acked")

    def test_busy_race_delivery_failure_stays_durable_and_retries(self):
        parent_id = "harness:alpha-race"
        self._alpha("alpha-race")
        self._beta("beta-race", parent_id=parent_id)

        real_deliver = _server._deliver_parent_callback_to_thread
        with mock.patch.object(_server, "_deliver_parent_callback_to_thread",
                               side_effect=RuntimeError("session is already busy")):
            result = _server._maybe_notify_parent_on_child_done("beta-race")
        self.assertTrue(result["notified"], result)
        self.assertFalse(result["delivered"], result)
        # M3b: the hot attempt claimed the record before the transport raised
        # (busy race). The claim is live and the record stays durable - nothing
        # is dropped and nothing is acked without confirmed acceptance.
        self.assertEqual(1, len(self._outbox_records().get("records", {})))
        self.assertEqual(0, len(_server._PARENT_WAKE_QUEUES.get(parent_id) or ()))
        self.assertEqual(self.warm_send.call_count, 0)

        # The at-least-once boundary: age the live claim past the wiring TTL,
        # then the watcher replay reclaims, re-routes on fresh evidence and
        # delivers exactly once.
        self._age_outbox_claims()
        with mock.patch.object(_server, "_deliver_parent_callback_to_thread", side_effect=real_deliver):
            _server._scan_child_completions_and_drain_once()
        self.assertEqual(self.warm_send.call_count, 1)
        self.assertIn("[Beta Completed]", self._messages()[-1])

    def test_duplicate_enqueue_is_rejected_for_the_same_turn(self):
        parent_id = "harness:alpha-dupeq"
        self._alpha("alpha-dupeq")
        item = {
            "child_id": "harness:beta-dupeq",
            "parent_id": parent_id,
            "turn_seq": 1,
            "finished_at": FIN_TS,
            "message": "[Beta Completed]\n- Beta: x",
            "sender": "beta_callback",
            "status": "done",
        }
        with mock.patch.object(_server._WARM_POOL, "is_busy", return_value=True):
            first = _server._enqueue_parent_callback(parent_id, item, attempt_drain=False)
            second = _server._enqueue_parent_callback(parent_id, dict(item), attempt_drain=False)
        self.assertEqual(first["queued"], 1)
        self.assertEqual(second["reason"], "duplicate")
        self.assertEqual(len(_server._PARENT_WAKE_QUEUES[parent_id]), 1)


class TestSafetyAndAntiLoopGuards(_ParentWakeTestBase):
    """Requirement 6: never wake the wrong thread, and never cascade a callback."""

    def _reason(self, run_id, **kwargs):
        result = _server._maybe_notify_parent_on_child_done(run_id, **kwargs)
        return result, result.get("reason")

    def test_self_parent_is_blocked(self):
        self._alpha("alpha-self")
        self._beta("beta-self", parent_id="harness:beta-self")
        result, reason = self._reason("beta-self")
        self.assertFalse(result["notified"], result)
        self.assertEqual(reason, "self_parent")
        self.assertEqual(self.warm_send.call_count, 0)

    def test_missing_parent_is_blocked(self):
        self._alpha("alpha-present")
        self._beta("beta-orphan", parent_id="harness:alpha-deleted")
        result, reason = self._reason("beta-orphan")
        self.assertFalse(result["notified"], result)
        self.assertEqual(reason, "parent_missing")
        self.assertEqual(self.warm_send.call_count, 0)
        # M3b: evidence state, not a permanent opt-out - the RAW parent ref is
        # durably held; the replay reroutes only upon verified successor /
        # leaf evidence. wp-bl9.15: the persist SUCCEEDED, so the watcher is
        # disarmed (the outbox owns every retry); a persist_failed would keep
        # notify_armed armed for the next scan.
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1)
        rec = next(iter(recs.values()))
        self.assertEqual(rec["original_parent_id"], "harness:alpha-deleted")
        self.assertEqual(rec["decision"], "hold")
        self.assertEqual(rec["state"], "pending")
        meta = _read_json(self.runs_dir / "beta-orphan.meta.json")
        self.assertFalse(meta.get("notify_armed"))
        self.assertEqual(meta.get("notified_turn_seq"), 1)
        self.assertEqual(meta.get("last_notified_finished_at"), FIN_TS)

    def test_archived_parent_is_blocked(self):
        self._alpha("alpha-archived")
        self._config({"archived_ids": ["harness:alpha-archived"]})
        self._beta("beta-arch", parent_id="harness:alpha-archived")
        result, reason = self._reason("beta-arch")
        self.assertFalse(result["notified"], result)
        self.assertEqual(reason, "parent_archived")
        self.assertEqual(self.warm_send.call_count, 0)
        # M3b: the RAW archived ref is durably held - never hot-sent; the
        # existing delivery gate refuses the archived target. wp-bl9.15: the
        # persist SUCCEEDED, so the watcher is disarmed (the outbox owns the
        # retry); a persist_failed would keep notify_armed armed.
        recs = self._outbox_records().get("records", {})
        self.assertEqual(len(recs), 1)
        self.assertEqual(next(iter(recs.values()))["original_parent_id"],
                         "harness:alpha-archived")
        meta = _read_json(self.runs_dir / "beta-arch.meta.json")
        self.assertFalse(meta.get("notify_armed"))
        self.assertEqual(meta.get("notified_turn_seq"), 1)
        self.assertEqual(meta.get("last_notified_finished_at"), FIN_TS)

    def test_non_alpha_parent_needs_an_explicit_opt_in(self):
        self._pup("pup-parent")

        self._beta("beta-to-pup", parent_id="harness:pup-parent")
        result, reason = self._reason("beta-to-pup")
        self.assertFalse(result["notified"], result)
        self.assertEqual(reason, "parent_not_alpha")
        self.assertEqual(self.warm_send.call_count, 0)

        self._beta("beta-to-pup-forced", parent_id="harness:pup-parent",
                   notify_parent_on_done=True)
        forced, forced_reason = self._reason("beta-to-pup-forced")
        self.assertTrue(forced["notified"], (forced, forced_reason))
        self.assertEqual(forced["parent_id"], "harness:pup-parent")
        self.assertTrue(forced["delivered"], forced)
        self.assertIn("[Beta Completed]", self._messages()[-1])

    def test_callback_sender_child_never_wakes_anyone(self):
        self._alpha("alpha-loop")

        self._beta("beta-loop-sender", parent_id="harness:alpha-loop",
                   notify_parent_on_done=True, last_turn_sender="beta_callback")
        result, reason = self._reason("beta-loop-sender")
        self.assertFalse(result["notified"], result)
        self.assertEqual(reason, "callback_loop_guard")

        self._beta("beta-loop-flag", parent_id="harness:alpha-loop",
                   notify_parent_on_done=True, triggered_by_callback=True)
        result2, reason2 = self._reason("beta-loop-flag")
        self.assertFalse(result2["notified"], result2)
        self.assertEqual(reason2, "callback_loop_guard")

        self.assertEqual(self.warm_send.call_count, 0)
        for run_id in ("beta-loop-sender", "beta-loop-flag"):
            self.assertFalse(_read_json(self.runs_dir / ("%s.meta.json" % run_id))["notify_armed"])

    def test_delivering_a_callback_stamps_the_parent_so_it_cannot_cascade(self):
        self._alpha("alpha-grandparent")
        self._alpha("alpha-parent")
        self._beta("beta-child", parent_id="harness:alpha-parent")

        ok, err = _server._deliver_parent_callback_to_thread(
            "harness:alpha-parent", "[Beta Completed]\n- Beta: child", sender="beta_callback"
        )
        self.assertTrue(ok, err)

        parent_meta = _read_json(self.runs_dir / "alpha-parent.meta.json")
        self.assertEqual(parent_meta["last_turn_sender"], "beta_callback")
        self.assertIs(parent_meta["triggered_by_callback"], True)
        self.assertFalse(parent_meta["notify_armed"])

        # The Alpha is itself a child of another Alpha: its own finish must not cascade.
        rooted = _read_json(self.runs_dir / "alpha-parent.meta.json")
        rooted["parent_id"] = "harness:alpha-grandparent"
        rooted["role"] = "beta"
        rooted["status"] = "done"
        rooted["finished_at"] = FIN_TS
        _write_json(self.runs_dir / "alpha-parent.meta.json", rooted)

        result = _server._maybe_notify_parent_on_child_done("alpha-parent", observed_running=True)
        self.assertFalse(result["notified"], result)
        self.assertEqual(result["reason"], "callback_loop_guard")
        self.assertEqual(self.warm_send.call_count, 1, "only the original callback was sent")


class TestTransportFinishPaths(_ParentWakeTestBase):
    """Requirement 7: every transport finishes by arming the parent-wake path."""

    def test_claude_warm_worker_result_line_schedules_notify_and_drain(self):
        self._alpha("alpha-warm")
        self._beta("beta-warm", parent_id="harness:alpha-warm", status="running", notify_armed=True)

        worker = _server._WarmWorker(
            session_key="harness:beta-warm",
            source="harness",
            session_id=str(uuid.uuid4()),
            cwd=str(self.repo_dir),
            model="claude-sonnet",
            run_id="beta-warm",
            add_dirs=(),
            permissions_fingerprint="fp",
        )
        result_line = json.dumps({
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": worker.session_id,
            "duration_ms": 900,
            "num_turns": 1,
            "usage": {"input_tokens": 3, "output_tokens": 4},
        })
        worker.proc = types.SimpleNamespace(
            stdout=io.StringIO(result_line + "\n"),
            stdin=None,
            pid=987654,
            poll=lambda: 0,
        )

        with mock.patch.object(_server, "_schedule_child_done_notification") as m_notify, \
             mock.patch.object(_server, "_schedule_parent_queue_drain") as m_drain:
            worker._reader_loop()

        m_notify.assert_called_once_with("beta-warm", observed_running=True)
        m_drain.assert_called_once_with("harness:beta-warm")
        meta = _read_json(self.runs_dir / "beta-warm.meta.json")
        self.assertEqual(meta["status"], "done")

    def test_provider_thread_notifies_parent_and_cleans_up(self):
        self._alpha("alpha-prov")
        self._beta("beta-prov", parent_id="harness:alpha-prov", status="running", notify_armed=True)

        with mock.patch.object(_providers, "run_provider_prompt",
                               return_value={"ok": True, "text": "All done",
                                             "duration_ms": 500}) as m_run:
            _server._spawn_provider_run_thread(
                run_id="beta-prov",
                model="antigravity-pro",
                cwd=str(self.repo_dir),
                prompt_text="Do the thing",
                sender="beta_callback",
            )
            self.assertTrue(_wait_for(lambda: self.warm_send.called and not _server._ACTIVE_PROVIDER_RUNS),
                "provider run never finished and notified parent")

        m_run.assert_called_once()
        self.assertEqual(_server._ACTIVE_PROVIDER_RUNS, set())
        meta = _read_json(self.runs_dir / "beta-prov.meta.json")
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["duration_s"], 0.5)
        self.assertTrue(self.warm_send.called)
        self.assertIn("[Beta Completed]", self._messages()[-1])

        first_line = (self.runs_dir / "beta-prov.events.jsonl").read_text(
            encoding="utf-8").splitlines()[0]
        item = _server._normalize_harness_event(json.loads(first_line))[0]
        self.assertEqual(item["sender_type"], "beta_callback")
        self.assertEqual(item["sender"], "Beta Callback")
        self.assertFalse(item["explicit_human"])

    def test_provider_thread_failure_still_wakes_the_parent(self):
        self._alpha("alpha-prov-err")
        self._beta("beta-prov-err", parent_id="harness:alpha-prov-err",
                   status="running", notify_armed=True)

        with mock.patch.object(_providers, "run_provider_prompt",
                               return_value={"ok": False, "error": "boom"}):
            _server._spawn_provider_run_thread(
                run_id="beta-prov-err",
                model="antigravity-pro",
                cwd=str(self.repo_dir),
                prompt_text="Do the thing",
            )
            self.assertTrue(_wait_for(lambda: self.warm_send.called and not _server._ACTIVE_PROVIDER_RUNS),
                "failing provider run never finished and notified parent")

        self.assertEqual(_server._ACTIVE_PROVIDER_RUNS, set())
        self.assertTrue(self.warm_send.called)
        text = self._messages()[-1]
        self.assertIn("[Beta Completed]", text)
        self.assertIn("- Status: failed", text)

    def test_antigravity_cli_run_notifies_parent_and_records_sender(self):
        agy_uuid = "99999999-8888-7777-6666-555555555555"
        self._alpha("alpha-agy")
        self._beta("beta-agy", parent_id="harness:alpha-agy", status="running", notify_armed=True)

        class _FakeProc:
            def __init__(self):
                self.pid = 24680
                lines = [
                    json.dumps({"event": "init", "conversation_id": agy_uuid,
                                "init": {"model": "gemini-4-neon"}}),
                    json.dumps({"event": "result", "conversation_id": agy_uuid,
                                "result": {"status": "SUCCESS", "response": "All done",
                                           "duration_seconds": 0.4, "num_turns": 1,
                                           "usage": {"input_tokens": 12, "output_tokens": 8}}}),
                ]
                self.stdout = io.StringIO("\n".join(lines) + "\n")
                self.stderr = io.StringIO("")
                self.stdin = None

            def wait(self, timeout=None):
                return 0

            def poll(self):
                return 0

        with mock.patch.object(_providers, "_find_agy_bin", return_value="agy"), \
             mock.patch.object(_providers, "resolve_agy_model", return_value="gemini-4-neon-high"), \
             mock.patch.object(_server._permissions, "get_effective_additional_dirs",
                               return_value=()), \
             mock.patch.object(_server.subprocess, "Popen", return_value=_FakeProc()):
            _server._spawn_agy_run_thread(
                run_id="beta-agy",
                model="antigravity-pro",
                cwd=str(self.repo_dir),
                prompt_text="Research the fix",
                sender="beta_callback",
            )
            self.assertTrue(_wait_for(lambda: self.warm_send.called and not _server._ACTIVE_PROVIDER_RUNS),
                "agy run never finished and notified parent")

        self.assertEqual(_server._ACTIVE_PROVIDER_RUNS, set())
        self.assertTrue(self.warm_send.called)
        self.assertIn("[Beta Completed]", self._messages()[-1])

        events = (self.runs_dir / "beta-agy.events.jsonl").read_text(encoding="utf-8").splitlines()
        first = _server._normalize_harness_event(json.loads(events[0]))[0]
        self.assertEqual(first["sender_type"], "beta_callback")
        self.assertFalse(first["explicit_human"])

    def test_stop_of_a_running_beta_schedules_notify_and_drain(self):
        self._alpha("alpha-stop")
        self._beta("beta-stop", parent_id="harness:alpha-stop", status="running",
                   notify_armed=True, pid=os.getpid())

        handler = _FakeHandler()
        with mock.patch.object(_server, "_kill_pid_tree") as m_kill, \
             mock.patch.object(_server, "_schedule_child_done_notification") as m_notify, \
             mock.patch.object(_server, "_schedule_parent_queue_drain") as m_drain:
            handler._post_stop("harness:beta-stop")

        self.assertEqual(handler.responses[0][0], 200, handler.responses)
        m_kill.assert_called_once()
        m_notify.assert_called_once_with("beta-stop", observed_running=True)
        m_drain.assert_called_once_with("harness:beta-stop")
        self.assertEqual(_read_json(self.runs_dir / "beta-stop.meta.json")["status"], "stopped")


class TestStandingRulesAndSkillSync(_ParentWakeTestBase):
    """Requirement 8: the Alpha-facing rules and their cross-provider fan-out."""

    RULE_4 = "## 4. Fire-and-Forget Beta Dispatch (Non-Blocking Alpha Turns)"
    RULE_5 = "## 5. Respect Pack Concurrency & Burn Limits (Queue + Drain)"

    def test_alpha_standing_rule_notice_covers_rules_four_and_five(self):
        notice = _server._ALPHA_STANDING_RULE_NOTICE

        self.assertIn("schedule()", notice)
        self.assertIn("notify_parent_on_done", notice)
        self.assertIn("ON by default", notice)
        self.assertIn("never block" if "never block" in notice else "Never block", notice)

        self.assertIn("Queue + Drain", notice)
        self.assertIn("AGENT_LIMIT", notice)
        self.assertIn("concurrency/burn limit", notice)

        self.assertNotIn("@", notice, "an '@' would trigger Alpha mention routing")
        self.assertNotIn("wolfe", notice.lower())

    def test_standing_rules_template_is_clean_utf8_lf_and_documents_both_rules(self):
        raw = (ROOT / "templates" / "antigravity-plugin-AGENTS.md").read_bytes()

        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "template must not carry a BOM")
        self.assertNotIn(b"\r\n", raw, "template must use LF line endings only")
        text = raw.decode("utf-8")
        self.assertEqual(raw.decode("utf-8").count("\r"), 0)

        self.assertIn(self.RULE_4, text)
        self.assertIn(self.RULE_5, text)
        self.assertIn("notify_parent_on_done", text)
        self.assertIn("beta_callback", text)
        self.assertIn("AGENT_LIMIT", text)

        # Rule #1 must defer to Rule #5's cap rather than contradict it.
        rule_one = text.split("## 2. ")[0]
        self.assertIn("concurrency/burn limit", rule_one)
        self.assertIn("Rule #5", rule_one)

    def test_sync_skills_fans_rules_four_and_five_out_to_all_three_providers(self):
        sync = _load_sync_skills()
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            claude_home = tmp / "claude"
            gemini_config = tmp / "gemini-config"
            codex_home = tmp / "codex"
            codex_home.mkdir(parents=True, exist_ok=True)

            report = sync.sync_skills(
                repo_dir=ROOT,
                claude_home=claude_home,
                gemini_config=gemini_config,
                codex_home=codex_home,
            )
            self.assertTrue(report["ok"], report.get("validation_errors"))
            self.assertEqual(report["targets"], ["claude", "antigravity", "codex"])

            checked = sync.sync_skills(
                repo_dir=ROOT,
                claude_home=claude_home,
                gemini_config=gemini_config,
                codex_home=codex_home,
                check_only=True,
            )
            self.assertTrue(checked["ok"], checked)

            targets = {
                "claude": claude_home / "rules" / "wolfepack-standing-rules.md",
                "antigravity": gemini_config / "plugins" / "wolfepack" / "rules" / "AGENTS.md",
                "codex": codex_home / "AGENTS.md",
            }
            for name, path in targets.items():
                with self.subTest(provider=name):
                    self.assertTrue(path.is_file(), "%s rules missing at %s" % (name, path))
                    body = path.read_text(encoding="utf-8")
                    self.assertIn(self.RULE_4, body)
                    self.assertIn(self.RULE_5, body)
                    self.assertIn("notify_parent_on_done", body)
                    self.assertIn("beta_callback", body)
                    self.assertIn("AGENT_LIMIT", body)
                    self.assertNotIn("<wolfepack-path>", body)
                    self.assertNotIn(b"\r\n", path.read_bytes())

            self.assertEqual(
                checked["results"]["claude"]["standing_rules"]["status"], "up_to_date"
            )
            self.assertEqual(
                checked["results"]["antigravity"]["plugin_rules"]["status"], "up_to_date"
            )
            self.assertEqual(
                checked["results"]["codex"]["standing_rules"]["status"], "up_to_date"
            )


if __name__ == "__main__":
    unittest.main()
