#!/usr/bin/env python3
"""Hermetic tests for the native Codex CLI transport (wp-4y0.28).

Covers the acceptance criteria for the P0 billing fix:
1. ``_execute_launch()`` with a codex_cli route runs the native CLI and persists
   transport/billing meta — and NEVER calls ``_launch_worker``/CCR OpenRouter.
2. A missing codex binary at spawn time is a hard 503 (``codex_cli_unavailable``),
   never a silent OpenRouter bill.
3. Turn 1 captures the ``thread.started`` thread_id; Turn 2+ runs
   ``codex exec resume <thread_id>`` with ``-m`` and ``-c model_reasoning_effort=``
   — never an OpenRouter fallback when the session_id is a UUID.
4. Model/effort mapping for codex-astra / codex-gpt / codex-mini (incl.
   xhigh/max -> high, unknown -> no flag).
5. ``_find_codex_bin()`` Windows Store (WindowsApps) discovery: the newest package
   version wins numerically, PermissionError is graceful, the LOCALAPPDATA
   execution alias and npm installs are found in the right precedence order.
6. The reply path (``_post_reply``) dispatches the native resume with zero
   OpenRouter fallback, handles a busy session (409) and a missing binary (503).
7. wp-4y0.30 paid-route gate: ``_deliver_bridge_message_to_thread`` and
   ``_deliver_parent_callback_to_thread`` refuse a ``blocked`` /
   ``requires_confirmation`` route with ``(False, reason)`` before any spawn,
   warm-pool send or parent-meta mutation — and the queued drain consumes such
   a callback exactly once instead of requeueing it.
8. wp-4y0.30 ``_codex_resume_failed`` matcher: codex thread/rollout/session
   markers match; generic tool errors ("file 'foo.py' not found") never drop
   the session.
9. wp-4y0.30 Pup ``OPENAI_API_KEY`` gating: a credential-less codex Pup keeps
   only the OpenAI key (providers.py parity); a non-codex model never inherits
   it.
10. wp-36c.9 dedicated profile: headless launches carry ``-p wolfeden`` only
    when the Profile V2 ``wolfeden.config.toml`` is present and valid in the
    codex home the child process reads AND ``config.toml`` has no legacy
    ``wolfeden`` profile conflict; every argv test pins ``CODEX_HOME`` to a
    planted temp dir so the real host ``~/.codex`` can never flip a result.

Every test is hermetic: no real codex/agy/claude binary is ever invoked, no
network is touched, and no user home-directory agent state (Claude, Codex or
WolfeDen) is read or written. All subprocesses are fake Popen stand-ins with
finite StringIO pipes (same recipe as the agy tests in ``test_async_parent_wake.py``).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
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

import agy_reaper  # noqa: E402
import antigravity_store as _agy_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402

CODEX_THREAD = "12345678-9abc-4def-8123-456789abcdef"
STALE_THREAD = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
NEW_THREAD = "99999999-8888-7777-6666-555555555555"

OLD_TS = "2026-12-01T00:00:00.000Z"
FIN_TS = "2026-12-18T09:30:00.000Z"

# Mirrors what resolve_execution_route() returns for a codex-* model on a
# stage-1 (installed + signed-in) codex CLI: plan credits, no fallback.
ROUTE_CODEX = {
    "effective_model": "codex-mini",
    "resolved_route": "codex-mini",
    "transport": "codex_cli",
    "billing_source": "plan",
    "billing_label": "Codex Plan",
    "fallback_level": 0,
    "warning": "",
    "blocked": False,
    "requires_confirmation": False,
}

# Mirrors what resolve_execution_route() returns for a claude-* model. The
# Alpha notify parent must never look like a native-CLI run: the parent
# callback drain resolves the route from the parent's model and would spawn a
# codex turn for it instead of delivering through the warm pool.
ROUTE_INTERACTIVE = {
    "requested_model": "claude-sonnet",
    "effective_model": "claude-sonnet",
    "resolved_route": "claude-sonnet",
    "transport": "claude_cli",
    "billing_source": "plan",
    "billing_label": "Claude Plan",
    "fallback_level": 0,
    "requires_confirmation": False,
    "blocked": False,
    "warning": "",
    "reason": "",
    "steps": [],
    "native_cli": {"claude": {}, "agy": {}, "codex": {}},
}

# Mirrors what resolve_execution_route() returns under a `block_api_fallback`
# policy when the native plan route is unavailable: the route is blocked, so
# BOTH automated delivery paths must stop with (False, reason) and never bill
# CCR/OpenRouter.
ROUTE_BLOCKED = {
    "requested_model": "codex-mini",
    "effective_model": "codex-mini",
    "resolved_route": "codex-mini",
    "transport": "blocked",
    "billing_source": "blocked",
    "billing_label": "Blocked",
    "fallback_level": 1,
    "requires_confirmation": False,
    "blocked": True,
    "warning": "",
    "reason": ("Native CLI is unavailable and your Routing Policy blocks "
               "falling back to paid OpenRouter API credits."),
    "steps": [],
}

# Mirrors what resolve_execution_route() returns under a `confirm_openrouter`
# policy: the effective route would bill paid OpenRouter API credits, so
# automated delivery must stop with (False, warning) until a human confirms.
ROUTE_CONFIRM = {
    "requested_model": "codex-mini",
    "effective_model": "OpenRouter/openai/gpt-6-luna",
    "resolved_route": "OpenRouter/openai/gpt-6-luna",
    "transport": "openrouter_ccr",
    "billing_source": "openrouter_api",
    "billing_label": "OpenRouter API",
    "fallback_level": 1,
    "requires_confirmation": True,
    "blocked": False,
    "warning": ("Native plan CLI unavailable. Running OpenRouter/openai/gpt-6-luna "
                "via CCR will use paid OpenRouter API credits."),
    "reason": "",
    "steps": [],
}


def _fake_route(*args, **kwargs):
    """Model-aware stand-in for resolve_execution_route: codex-* models get
    the stage-1 codex route; anything else gets the Claude Plan route."""
    model = args[0] if args else kwargs.get("model", "")
    if str(model or "").strip().lower().startswith("codex"):
        return dict(ROUTE_CODEX)
    return dict(ROUTE_INTERACTIVE)


def _write_json(path, data):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def _wait_for(predicate, timeout=8.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _codex_event(obj):
    """Wrap one event in the real Codex CLI's ``{"id": ..., "msg": {...}}`` envelope."""
    return json.dumps({"id": "evt_%s" % uuid.uuid4().hex[:8], "msg": obj}, ensure_ascii=False)


def _flat(obj):
    """A flat (non-envelope) JSONL line, for the shapes ``_unwrap_cli_event`` also supports."""
    return json.dumps(obj, ensure_ascii=False)


def _thread_started(tid):
    return _codex_event({"type": "thread.started", "thread_id": tid})


def _reasoning(text="Weighing the options..."):
    return _codex_event({
        "type": "item.completed",
        "item": {"id": "item_think_1", "type": "reasoning", "text": text},
    })


def _command_started(command="git status"):
    return _codex_event({
        "type": "item.started",
        "item": {"id": "item_cmd_1", "type": "command_execution", "command": command},
    })


def _command_completed(output="on main, clean", exit_code=0):
    return _codex_event({
        "type": "item.completed",
        "item": {
            "id": "item_cmd_1", "type": "command_execution", "command": "git status",
            "aggregated_output": output, "exit_code": exit_code,
        },
    })


def _agent_message(text, item_id="item_msg_1"):
    return _codex_event({
        "type": "item.completed",
        "item": {"id": item_id, "type": "agent_message", "text": text},
    })


def _turn_completed(usage=None):
    if usage is None:
        usage = {"input_tokens": 5, "output_tokens": 3, "cached_input_tokens": 1}
    return _codex_event({"type": "turn.completed", "usage": usage})


def _turn_failed(message="stream disconnected"):
    return _codex_event({"type": "turn.failed", "error": {"message": message}})


class _FakeStdin(io.StringIO):
    """StringIO that survives close() so a test can assert what codex received."""

    def close(self):
        pass  # keep the buffer readable; the real pipe close is a no-op here


class _FakeProc:
    """Fake codex.exe: finite pipes, instant exit. Mirrors the agy fake in
    ``test_async_parent_wake.py`` — ``poll()`` returning immediately is all the
    reaper and the streaming reader need."""

    def __init__(self, stdout_lines=(), stderr_text="", rc=0, pid=24680, feed_stdin=False):
        self.pid = pid
        lines = list(stdout_lines)
        self.stdout = io.StringIO(("\n".join(lines) + "\n") if lines else "")
        self.stderr = io.StringIO(stderr_text)
        self.stdin = _FakeStdin() if feed_stdin else None
        self._rc = rc
        self.killed = False

    def wait(self, timeout=None):
        return self._rc

    def poll(self):
        return self._rc

    def terminate(self):
        self.killed = True

    def kill(self):
        self.killed = True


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


class _CodexTransportTestBase(unittest.TestCase):
    """Hermetic base (same recipe as ``_ParentWakeTestBase``): every
    WolfeDen/Bridge/Council/Provider path lives in a TemporaryDirectory."""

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
        self.tokens_path = self.root / "wt-runtime.json"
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
        # Never the real per-user transcript root: only this run's isolated dir.
        stack(mock.patch.object(_server, "PROJECTS_DIR", self.claude_projects))
        stack(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        stack(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        stack(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        stack(mock.patch.object(_server, "DEMO_MODE", False))
        stack(mock.patch.object(_server, "_router_profiles_dirs", return_value=[]))
        stack(mock.patch.object(_agy_store, "list_antigravity_sessions", return_value=[]))
        # Collaborators that only add noise/cost and are not under test.
        stack(mock.patch.object(_server, "_compute_spend_guard", return_value={}))
        stack(mock.patch.object(_server, "_compute_spend_guard_stale", return_value={}))
        stack(mock.patch.object(_server, "_attach_git_pr", side_effect=lambda s: s))
        stack(mock.patch.object(_server, "_attach_plan_quota_stats", side_effect=lambda s, **kw: s))
        stack(mock.patch.object(_server, "_session_billing_info", return_value=("subscription", "Plan")))
        stack(mock.patch.object(_server, "_git_branch_for", return_value=(None, "")))
        stack(mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None))
        stack(mock.patch.object(_server, "_record_launch_event", return_value=None))
        stack(mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None))
        stack(mock.patch.object(_server, "_get_pulse_status_for_banner", return_value=None))
        stack(mock.patch.object(_providers, "load_profiles_state", return_value={"profiles": []}))
        stack(mock.patch.object(_providers, "resolve_execution_route", side_effect=_fake_route))
        # No warm worker may ever start a real process from these tests.
        stack(mock.patch.object(_server._WARM_POOL, "send_message", new=self.warm_send))
        # The cold OpenRouter worker must never run for a codex_cli route; the
        # mock doubles as the "zero OpenRouter billing" assertion point.
        self.launch_worker_mock = stack(mock.patch.object(
            _server, "_launch_worker", return_value=mock.Mock(pid=4321)))
        stack(mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
                "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log),
                "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                "WOLFEDEN_PROJECTS_DIRS": "",
                # wp-36c.9 hermeticity: the codex profile flag depends only on
                # this planted CODEX_HOME (absent unless a test plants one),
                # never on the real host ~/.codex.
                "CODEX_HOME": str(self.root / "codex-home"),
            },
        ))
        # Generous inline budget so a test deterministically observes the
        # dispatch worker's real outcome (202/409/503) instead of the
        # production optimistic-202 fast path.
        stack(mock.patch.object(_server, "_REPLY_INLINE_BUDGET_S", 5.0))

        self._reset_caches()
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()

    def tearDown(self):
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()
        _server._ACTIVE_CLAUDE_PROCS.clear()
        _server._SESSION_NAME_MAP = self.prev_name_map
        _server._ACTIVE_PROVIDER_RUNS.clear()
        agy_reaper.reset_tracked_agy_procs()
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
        reset_server_caches()

    # ------------------------------------------------------------------ helpers

    def _harness_meta(self, run_id, *, role, label=None, status="done", parent_id=None,
                      parent_session_id=None, finish=FIN_TS, cwd=None, **extra):
        meta = {
            "run_id": run_id,
            "label": label or run_id,
            "role": role,
            "model": "codex-mini",
            "requested_model": "codex-mini",
            "resolved_model": "codex-mini",
            "transport": "codex_cli",
            "billing_source": "plan",
            "billing_label": "Codex Plan",
            "actual_model": "gpt-6-luna",
            "cwd": str(cwd or self.repo_dir),
            "permission_mode": "acceptEdits",
            "effort": "medium",
            "status": status,
            "pid": None,
            "started_at": OLD_TS,
            "updated_at": OLD_TS,
            "finished_at": finish if status != "running" else None,
            "session_id": CODEX_THREAD,
            "codex_thread_id": CODEX_THREAD,
            "parent_id": parent_id,
            "parent_session_id": parent_session_id,
        }
        meta.update(extra)
        _write_json(self.runs_dir / ("%s.meta.json" % run_id), meta)
        return meta

    def _alpha(self, run_id="alpha-codex", **extra):
        """A pre-existing Harness Alpha (notify target for a Beta callback).

        Claude-flavoured like the agy precedent: if the parent meta looked
        like a codex run, the callback drain would re-spawn the parent as a
        native codex turn instead of delivering through the warm pool.
        """
        extra.setdefault("model", "claude-sonnet")
        extra.setdefault("requested_model", "claude-sonnet")
        extra.setdefault("resolved_model", "Anthropic/claude-sonnet")
        extra.setdefault("transport", "claude_cli")
        extra.setdefault("billing_source", "subscription")
        extra.setdefault("billing_label", "Max Plan")
        extra.setdefault("actual_model", "claude-sonnet")
        return self._harness_meta(run_id, role="alpha", label="Wolfe", **extra)

    def _beta(self, run_id="beta-codex", **extra):
        """A pre-existing Harness Beta on a codex_cli run."""
        extra.setdefault("notify_armed", True)
        extra.setdefault("turn_seq", 1)
        return self._harness_meta(run_id, role="beta", label="Beta: codex turn", **extra)

    def _messages(self):
        """Every callback body handed to the (mocked) warm pool, in call order."""
        out = []
        for call in self.warm_send.call_args_list:
            if "prompt_text" in call.kwargs:
                out.append(call.kwargs["prompt_text"])
            else:
                strs = [a for a in call.args if isinstance(a, str)]
                out.append(max(strs, key=len) if strs else "")
        return out


# ---------------------------------------------------------------------------
# 4. Model / effort mapping (pure functions)
# ---------------------------------------------------------------------------

class TestResolveCodexModelAndEffort(unittest.TestCase):
    def test_all_three_codex_models_map_to_the_provider_models_tail(self):
        self.assertEqual(_providers.resolve_codex_model("codex-astra"), "gpt-6.2-astra")
        self.assertEqual(_providers.resolve_codex_model("codex-gpt"), "gpt-6.2-sol")
        self.assertEqual(_providers.resolve_codex_model("codex-mini"), "gpt-6-luna")

    def test_unknown_and_empty_models_fall_back_safely(self):
        # Empty input defaults to codex-mini, which maps to gpt-6-luna.
        self.assertEqual(_providers.resolve_codex_model(""), "gpt-6-luna")
        # An unregistered future codex model still runs under its own key.
        self.assertEqual(_providers.resolve_codex_model("codex-future"), "codex-future")

    def test_effort_mapping_includes_xhigh_and_max(self):
        for eff in ("minimal", "low", "medium", "high"):
            self.assertEqual(_providers.resolve_codex_effort(eff), eff)
        self.assertEqual(_providers.resolve_codex_effort("xhigh"), "high")
        self.assertEqual(_providers.resolve_codex_effort("max"), "high")
        self.assertEqual(_providers.resolve_codex_effort(" HIGH "), "high")
        self.assertEqual(_providers.resolve_codex_effort(""), "")
        self.assertEqual(_providers.resolve_codex_effort("bogus"), "")


# ---------------------------------------------------------------------------
# 3a. JSONL parsing (pure functions, flat + real nested envelope)
# ---------------------------------------------------------------------------

class TestParseCodexJsonOutput(unittest.TestCase):
    def test_flat_jsonl_captures_thread_id_and_answer(self):
        stdout = "\n".join([
            _flat({"type": "thread.started", "thread_id": CODEX_THREAD}),
            _flat({"type": "item.completed",
                   "item": {"id": "i1", "type": "agent_message", "text": "Flat answer"}}),
            _flat({"type": "turn.completed", "usage": {"input_tokens": 1}}),
        ]) + "\n"
        ok, text, err, sid = _providers._parse_json_cli_output(stdout, "", 0)
        self.assertTrue(ok)
        self.assertEqual(text, "Flat answer")
        self.assertIsNone(err)
        self.assertEqual(sid, CODEX_THREAD)

    def test_nested_envelope_is_unwrapped(self):
        stdout = "\n".join([
            _thread_started(CODEX_THREAD),
            _agent_message("Nested answer"),
        ]) + "\n"
        ok, text, err, sid = _providers._parse_json_cli_output(stdout, "", 0)
        self.assertTrue(ok)
        self.assertEqual(text, "Nested answer")
        self.assertEqual(sid, CODEX_THREAD)

    def test_turn_failed_reports_the_error_and_keeps_the_thread_id(self):
        stdout = "\n".join([
            _thread_started(CODEX_THREAD),
            _turn_failed("boom"),
        ]) + "\n"
        ok, text, err, sid = _providers._parse_json_cli_output(stdout, "", 0)
        self.assertFalse(ok)
        self.assertEqual(err, "boom")
        self.assertEqual(sid, CODEX_THREAD)

    def test_plain_text_output_still_passes_through(self):
        ok, text, err, sid = _providers._parse_json_cli_output("just text", "", 0)
        self.assertTrue(ok)
        self.assertEqual(text, "just text")
        self.assertIsNone(sid)


# ---------------------------------------------------------------------------
# 2/3. providers.run_provider_prompt codex branch (mocked subprocesses)
# ---------------------------------------------------------------------------

class TestProvidersCodexDispatch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cwd = str(pathlib.Path(self._tmp.name))
        self.addCleanup(self._tmp.cleanup)
        # wp-36c.9 hermeticity: the profile flag depends only on this planted
        # CODEX_HOME (absent unless a test plants one), never on the real host
        # ~/.codex.
        self.codex_home = pathlib.Path(self._tmp.name) / "codex-home"
        self._codex_env = contextlib.ExitStack()
        self.addCleanup(self._codex_env.close)
        self._codex_env.enter_context(mock.patch.dict(
            os.environ, {"CODEX_HOME": str(self.codex_home)}))

    def test_missing_binary_refuses_to_bill_openrouter(self):
        with mock.patch.object(_providers, "_find_codex_bin", return_value=None), \
             mock.patch.object(_providers, "_run_ccr_turn") as m_ccr, \
             mock.patch.object(_providers, "_run_streaming_subprocess") as m_stream:
            res = _providers.run_provider_prompt("codex-astra", "hello", self.cwd)
        self.assertFalse(res["ok"])
        self.assertEqual(res["transport"], "cli")
        self.assertIn("refusing to bill OpenRouter", res["error"])
        self.assertIn("codex-astra", res["error"])
        m_ccr.assert_not_called()
        m_stream.assert_not_called()

    def test_turn_one_executes_native_with_model_and_effort_flags(self):
        captured = {}

        def fake_stream(argv, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured["argv"] = list(argv)
            captured["input_text"] = input_text
            return (True, "native answer", None, CODEX_THREAD)

        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream), \
             mock.patch.object(_providers, "_run_ccr_turn") as m_ccr:
            res = _providers.run_provider_prompt(
                "codex-gpt", "big prompt body", self.cwd, effort="medium",
                on_event=lambda ev: None,
            )
        # codex-cli 0.179.0 (wp-4y0.32): `--full-auto` was removed; a fresh
        # thread leads with `--skip-git-repo-check --json` and the approval
        # flag is `--approve-for-me`.
        self.assertEqual(captured["argv"], [
            "codex", "exec", "--skip-git-repo-check", "--json", "--approve-for-me",
            "-m", "gpt-6.2-sol", "-c", "model_reasoning_effort=medium", "-",
        ])
        self.assertEqual(captured["input_text"], "big prompt body")
        self.assertTrue(res["ok"])
        self.assertEqual(res["transport"], "cli")
        self.assertEqual(res["text"], "native answer")
        self.assertEqual(res["session_id"], CODEX_THREAD)
        m_ccr.assert_not_called()

    def test_resume_turn_carries_thread_id_model_and_effort_flags(self):
        captured = {}

        def fake_stream(argv, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured["argv"] = list(argv)
            return (True, "resumed", None, CODEX_THREAD)

        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream), \
             mock.patch.object(_providers, "_run_ccr_turn") as m_ccr:
            res = _providers.run_provider_prompt(
                "codex-mini", "continue", self.cwd, effort="high",
                session_id=CODEX_THREAD, on_event=lambda ev: None,
            )
        argv = captured["argv"]
        # wp-4y0.32: approval flags precede `resume` (clap: `codex exec` takes
        # `[OPTIONS] <COMMAND> [ARGS]`), `--skip-git-repo-check --json` follow
        # the thread id.
        self.assertEqual(argv[:7], [
            "codex", "exec", "--approve-for-me", "resume", CODEX_THREAD,
            "--skip-git-repo-check", "--json",
        ])
        self.assertIn("model_reasoning_effort=high", argv)
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6-luna")
        self.assertEqual(argv[-1], "-")
        self.assertTrue(res["ok"])
        self.assertEqual(res["transport"], "cli")
        m_ccr.assert_not_called()

    def test_new_session_ignores_a_uuid_and_starts_fresh(self):
        captured = {}

        def fake_stream(argv, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured["argv"] = list(argv)
            return (True, "fresh", None, None)

        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream):
            _providers.run_provider_prompt(
                "codex-mini", "go", self.cwd, session_id=CODEX_THREAD,
                new_session=True, on_event=lambda ev: None,
            )
        self.assertNotIn("resume", captured["argv"])
        self.assertEqual(captured["argv"][1], "exec")

    def test_non_uuid_session_id_does_not_resume(self):
        captured = {}

        def fake_stream(argv, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured["argv"] = list(argv)
            return (True, "fresh", None, None)

        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream):
            _providers.run_provider_prompt(
                "codex-mini", "go", self.cwd, session_id="claude:not-a-uuid",
                on_event=lambda ev: None,
            )
        self.assertNotIn("resume", captured["argv"])

    def test_plan_mode_uses_read_only_sandbox(self):
        captured = {}

        def fake_stream(argv, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured["argv"] = list(argv)
            return (True, "plan", None, None)

        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream):
            _providers.run_provider_prompt(
                "codex-mini", "go", self.cwd, permission_mode="plan",
                on_event=lambda ev: None,
            )
        # wp-4y0.32: plan mode maps to codex-cli 0.179.0 `-s read-only` (the
        # removed `--full-auto` is gone); the approval flag is never combined.
        argv = captured["argv"]
        self.assertIn("-s", argv)
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        self.assertNotIn("--approve-for-me", argv)
        self.assertNotIn("--full-auto", argv)

    def test_non_streaming_codex_turn_parses_jsonl_and_captures_thread(self):
        stdout = "\n".join([
            _flat({"type": "thread.started", "thread_id": CODEX_THREAD}),
            _flat({"type": "item.completed",
                   "item": {"id": "i1", "type": "agent_message", "text": "Non-stream answer"}}),
            _flat({"type": "turn.completed", "usage": {"input_tokens": 2}}),
        ]) + "\n"
        proc = types.SimpleNamespace(stdout=stdout, stderr="", returncode=0)
        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers, "_run_subprocess", return_value=proc) as m_rs, \
             mock.patch.object(_providers, "_run_ccr_turn") as m_ccr:
            res = _providers.run_provider_prompt("codex-mini", "go", self.cwd)
        self.assertTrue(res["ok"])
        self.assertEqual(res["transport"], "cli")
        self.assertEqual(res["text"], "Non-stream answer")
        self.assertEqual(res["session_id"], CODEX_THREAD)
        m_ccr.assert_not_called()
        # The prompt is fed to codex on stdin, never via argv.
        call = m_rs.call_args
        if "input_text" in call.kwargs:
            fed = call.kwargs["input_text"]
        else:
            fed = call.args[4] if len(call.args) == 5 else None
        self.assertEqual(fed, "go")

    def test_streaming_end_to_end_captures_thread_and_feeds_stdin(self):
        proc = _FakeProc(
            stdout_lines=[
                _thread_started(CODEX_THREAD),
                _reasoning(),
                _agent_message("Native codex answer"),
                _turn_completed(),
            ],
            rc=0, pid=4242, feed_stdin=True,
        )
        events = []
        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers.subprocess, "Popen", return_value=proc) as m_popen:
            res = _providers.run_provider_prompt(
                "codex-mini", "Native e2e prompt", self.cwd, effort="low",
                on_event=events.append,
            )
        self.assertTrue(res["ok"])
        self.assertEqual(res["transport"], "cli")
        self.assertEqual(res["text"], "Native codex answer")
        self.assertEqual(res["session_id"], CODEX_THREAD)
        argv = list(m_popen.call_args.args[0])
        self.assertEqual(argv, [
            "codex", "exec", "--skip-git-repo-check", "--json", "--approve-for-me",
            "-m", "gpt-6-luna", "-c", "model_reasoning_effort=low", "-",
        ])
        kinds = [ev.get("kind") for ev in events]
        self.assertIn("thinking", kinds)
        self.assertIn("text", kinds)
        self.assertTrue(_wait_for(lambda: proc.stdin.getvalue() == "Native e2e prompt"),
                        "prompt was never written to codex stdin")


# ---------------------------------------------------------------------------
# 4b. wp-36c.9 dedicated `-p wolfeden` profile flag (providers.py dispatch)
# ---------------------------------------------------------------------------

_PROFILE_CONFIG_BODY = (
    'project_doc_fallback_filenames = ["CLAUDE.md"]\n'
    "project_doc_max_bytes = 131072\n"
)


class TestCodexWolfedenProfileFlag(unittest.TestCase):
    """The headless dispatch carries ``-p wolfeden`` only when Profile V2
    ``wolfeden.config.toml`` is valid in the codex home the child process reads
    and ``config.toml`` defines no legacy conflict; explicit ``-m`` / ``-c``
    overrides are always kept."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.cwd = str(pathlib.Path(self._tmp.name))
        self.codex_home = pathlib.Path(self._tmp.name) / "codex-home"
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        # Hermetic on two axes: CODEX_HOME is a planted temp dir (absent unless
        # a test plants the profile there), and the tier/role vars are pinned
        # empty so an inherited Pup-sandbox role can never scrub the env or
        # redirect profile resolution into a sandbox home.
        stack.enter_context(mock.patch.dict(os.environ, {
            "CODEX_HOME": str(self.codex_home),
            "WOLFEDEN_TIER": "",
            "WOLFEDEN_ROLE": "",
        }))

    def plant_codex_profile(self):
        self.codex_home.mkdir(parents=True, exist_ok=True)
        (self.codex_home / "wolfeden.config.toml").write_text(_PROFILE_CONFIG_BODY, encoding="utf-8")

    def _capture_argv(self, **kwargs):
        captured = {}

        def fake_stream(argv, cwd, env, timeout, input_text=None, on_event=None, stop_event=None):
            captured["argv"] = list(argv)
            return (True, "ok", None, CODEX_THREAD)

        # on_event is what selects the streaming seam (`streaming = on_event is
        # not None`), the same one the sibling dispatch tests mock.
        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_providers, "_run_streaming_subprocess", side_effect=fake_stream):
            _providers.run_provider_prompt(
                "codex-mini", "go", self.cwd, on_event=lambda ev: None, **kwargs)
        return captured["argv"]

    def test_fresh_launch_carries_profile_flag_and_keeps_explicit_overrides(self):
        self.plant_codex_profile()
        argv = self._capture_argv(effort="medium")
        self.assertEqual(argv, [
            "codex", "exec", "-p", "wolfeden", "--skip-git-repo-check", "--json", "--approve-for-me",
            "-m", "gpt-6-luna", "-c", "model_reasoning_effort=medium", "-",
        ])

    def test_resume_launch_carries_profile_flag_before_resume(self):
        self.plant_codex_profile()
        argv = self._capture_argv(session_id=CODEX_THREAD, effort="high")
        self.assertIn("resume", argv)
        self.assertEqual(argv[:6], [
            "codex", "exec", "-p", "wolfeden", "--approve-for-me", "resume",
        ])
        self.assertEqual(argv[argv.index("resume") + 1], CODEX_THREAD)
        # Explicit overrides survive the profile flag.
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6-luna")
        self.assertIn("model_reasoning_effort=high", argv)

    def test_absent_profile_keeps_argv_byte_identical(self):
        argv = self._capture_argv(effort="medium")
        self.assertNotIn("-p", argv)
        self.assertEqual(argv, [
            "codex", "exec", "--skip-git-repo-check", "--json", "--approve-for-me",
            "-m", "gpt-6-luna", "-c", "model_reasoning_effort=medium", "-",
        ])

    def test_profile_in_a_different_codex_home_is_not_used(self):
        # CODEX_HOME wins over any other candidate location: a profile planted
        # elsewhere must not flip the flag while the planted CODEX_HOME is bare.
        other = pathlib.Path(self._tmp.name) / "other-home" / ".codex"
        other.mkdir(parents=True, exist_ok=True)
        (other / "wolfeden.config.toml").write_text(_PROFILE_CONFIG_BODY, encoding="utf-8")
        argv = self._capture_argv()
        self.assertNotIn("-p", argv)

    def test_user_owned_profile_without_marker_or_keys_is_not_activated(self):
        # Ash should-fix regression (wp-36c.9): a wolfeden.config.toml the
        # wolfepack sync never wrote -- no managed marker, no managed key -- is
        # the user's own file and must NOT flip -p wolfeden.
        self.codex_home.mkdir(parents=True, exist_ok=True)
        (self.codex_home / "wolfeden.config.toml").write_text(
            'model = "o3"\n[features]\nmulti_agent = true\n', encoding="utf-8")
        self.assertFalse(_providers.codex_wolfeden_profile_available())
        self.assertEqual(_providers.codex_profile_args(), [])
        self.assertNotIn("-p", self._capture_argv())
        # A managed key WITHOUT the marker still activates: the sync leaves a
        # user-defined managed key alone (skipped_user_defined), but the file
        # does configure the project-doc keys the profile exists for.
        (self.codex_home / "wolfeden.config.toml").write_text(
            "project_doc_max_bytes = 8192\n", encoding="utf-8")
        self.assertTrue(_providers.codex_wolfeden_profile_available())
        self.assertEqual(_providers.codex_profile_args(), ["-p", "wolfeden"])

    def test_resolve_codex_profile_home_precedence(self):
        # Ash should-fix: one shared resolver for both call sites -- env
        # CODEX_HOME wins, then the Pup sandbox's .codex, then None (the
        # availability helper falls back to os.environ / ~/.codex).
        sandbox = pathlib.Path(self._tmp.name) / "sandbox"
        self.assertEqual(
            _providers.resolve_codex_profile_home({"CODEX_HOME": "  /tmp/ch  "}),
            "/tmp/ch")
        self.assertEqual(
            _providers.resolve_codex_profile_home({"CODEX_HOME": ""}, pup_sandbox_home=str(sandbox)),
            str(sandbox / ".codex"))
        self.assertEqual(
            _providers.resolve_codex_profile_home(
                {"CODEX_HOME": str(self.codex_home)}, pup_sandbox_home=str(sandbox)),
            str(self.codex_home))
        self.assertIsNone(_providers.resolve_codex_profile_home({}, pup_sandbox_home=None))
        self.assertIsNone(_providers.resolve_codex_profile_home(None))

    def test_helper_resolution_precedence_and_fail_open(self):
        base = pathlib.Path(self._tmp.name)
        planted = base / "planted"
        planted.mkdir(parents=True, exist_ok=True)
        (planted / "wolfeden.config.toml").write_text(_PROFILE_CONFIG_BODY, encoding="utf-8")
        # Explicit codex_home argument wins.
        self.assertTrue(_providers.codex_wolfeden_profile_available(str(planted)))
        self.assertEqual(_providers.codex_profile_args(str(planted)), ["-p", "wolfeden"])

        # Benign config.toml (other profiles / commented legacy) stays green.
        benign = base / "benign"
        benign.mkdir(parents=True, exist_ok=True)
        (benign / "wolfeden.config.toml").write_text(_PROFILE_CONFIG_BODY, encoding="utf-8")
        (benign / "config.toml").write_text(
            '# [profiles.wolfeden]\n# profile = "wolfeden"\n[profiles.mine]\nmodel = "o3"\n',
            encoding="utf-8",
        )
        self.assertTrue(_providers.codex_wolfeden_profile_available(str(benign)))
        self.assertEqual(_providers.codex_profile_args(str(benign)), ["-p", "wolfeden"])

        # Bare dir / missing dir / legacy-only config.toml all fail open to [].
        bare = base / "bare"
        bare.mkdir(parents=True, exist_ok=True)
        self.assertFalse(_providers.codex_wolfeden_profile_available(str(bare)))
        self.assertFalse(_providers.codex_wolfeden_profile_available(str(planted / "nope")))
        self.assertEqual(_providers.codex_profile_args(str(bare)), [])
        legacy_only = base / "legacy-only"
        legacy_only.mkdir(parents=True, exist_ok=True)
        (legacy_only / "config.toml").write_text(
            '[profiles.wolfeden]\nproject_doc_max_bytes = 131072\n', encoding="utf-8")
        self.assertFalse(_providers.codex_wolfeden_profile_available(str(legacy_only)))

        # Empty, invalid TOML, or directory in place of wolfeden.config.toml fails open.
        empty = base / "empty"
        empty.mkdir(parents=True, exist_ok=True)
        (empty / "wolfeden.config.toml").write_text("  \n", encoding="utf-8")
        self.assertFalse(_providers.codex_wolfeden_profile_available(str(empty)))
        corrupt = base / "corrupt"
        corrupt.mkdir(parents=True, exist_ok=True)
        (corrupt / "wolfeden.config.toml").write_text('model = ["unclosed\n', encoding="utf-8")
        self.assertFalse(_providers.codex_wolfeden_profile_available(str(corrupt)))
        weird = base / "weird"
        (weird / "wolfeden.config.toml").mkdir(parents=True, exist_ok=True)
        self.assertFalse(_providers.codex_wolfeden_profile_available(str(weird)))

        # Legacy conflict in config.toml disables -p wolfeden even when wolfeden.config.toml exists.
        for name, cfg_text in (
            ("conflict-table", '[profiles.wolfeden]\nproject_doc_max_bytes = 8192\n'),
            ("conflict-dotted", 'profiles.wolfeden.model = "o3"\n'),
            ("conflict-key", 'profile = "wolfeden"\n'),
            ("conflict-malformed", '[profiles.wolfeden]\nbroken = [1, 2\n'),
        ):
            with self.subTest(conflict=name):
                d = base / name
                d.mkdir(parents=True, exist_ok=True)
                (d / "wolfeden.config.toml").write_text(_PROFILE_CONFIG_BODY, encoding="utf-8")
                (d / "config.toml").write_text(cfg_text, encoding="utf-8")
                self.assertFalse(_providers.codex_wolfeden_profile_available(str(d)))
                self.assertEqual(_providers.codex_profile_args(str(d)), [])


# ---------------------------------------------------------------------------
# 5. _find_codex_bin() discovery (Windows Store / npm / alias precedence)
# ---------------------------------------------------------------------------

@unittest.skipIf(os.name != "nt", "Windows Store discovery is Windows-only")
class TestFindCodexBinWindowsDiscovery(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.pf = self.root / "Program Files"
        self.appdata = self.root / "Roaming"
        self.localapp = self.root / "Local"
        self.home = self.root / "home"
        for d in (self.pf, self.appdata, self.localapp, self.home):
            d.mkdir(parents=True, exist_ok=True)
        self._stack = contextlib.ExitStack()
        stack = self._stack.enter_context
        stack(mock.patch.dict(os.environ, {
            "ProgramFiles": str(self.pf),
            "APPDATA": str(self.appdata),
            "LOCALAPPDATA": str(self.localapp),
        }))
        stack(mock.patch.object(_providers.shutil, "which", return_value=None))
        stack(mock.patch.object(pathlib.Path, "home", return_value=self.home))

    def tearDown(self):
        self._stack.close()
        self._tmp.cleanup()

    def _pkg(self, version):
        pkg = self.pf / "WindowsApps" / ("OpenAI.Codex_%s_x64__8wekyb3d8bbwe" % version)
        res = pkg / "app" / "resources"
        res.mkdir(parents=True, exist_ok=True)
        (res / "codex.exe").write_bytes(b"MZ")
        return res / "codex.exe"

    def test_windowsapps_newest_version_wins(self):
        self._pkg("1.2.3.0")
        newer = self._pkg("1.10.0.0")
        # Sanity: plain lexicographic order would pick the OLDER package first,
        # so this also proves the numeric version sort.
        self.assertLess("OpenAI.Codex_1.10.0.0_x64__8wekyb3d8bbwe",
                        "OpenAI.Codex_1.2.3.0_x64__8wekyb3d8bbwe")
        self.assertEqual(_providers._find_codex_bin(), str(newer))

    def test_localappdata_execution_alias_is_found(self):
        alias = self.localapp / "Microsoft" / "WindowsApps"
        alias.mkdir(parents=True)
        (alias / "codex.exe").write_bytes(b"MZ")
        self.assertEqual(_providers._find_codex_bin(), str(alias / "codex.exe"))

    def test_npm_install_takes_precedence_over_store_alias(self):
        npm = self.appdata / "npm"
        npm.mkdir(parents=True)
        (npm / "codex.cmd").write_text("@echo off\r\n", encoding="utf-8")
        alias = self.localapp / "Microsoft" / "WindowsApps"
        alias.mkdir(parents=True)
        (alias / "codex.exe").write_bytes(b"MZ")
        self.assertEqual(_providers._find_codex_bin(), str(npm / "codex.cmd"))

    def test_path_which_takes_precedence_over_everything(self):
        with mock.patch.object(_providers.shutil, "which", return_value=r"C:\somewhere\codex.exe"):
            self.assertEqual(_providers._find_codex_bin(), r"C:\somewhere\codex.exe")

    def test_permission_error_on_windowsapps_is_graceful(self):
        self._pkg("1.5.0.0")
        with mock.patch.object(pathlib.Path, "glob", side_effect=PermissionError("denied")):
            self.assertIsNone(_providers._find_codex_bin())


# ---------------------------------------------------------------------------
# 1/2/3. server._spawn_codex_run_thread (fake Popen, real pump/reaper/notify)
# ---------------------------------------------------------------------------

def _events_of(runs_dir, run_id):
    path = pathlib.Path(runs_dir) / ("%s.events.jsonl" % run_id)
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class TestSpawnCodexRunThread(_CodexTransportTestBase):
    def test_codex_turn_runs_native_cli_captures_thread_and_never_bills_openrouter(self):
        self._alpha("alpha-cx")
        self._beta("beta-cx", parent_id="harness:alpha-cx", status="running")
        proc = _FakeProc(
            stdout_lines=[
                _thread_started(CODEX_THREAD),
                _reasoning(),
                _command_started("git status"),
                _command_completed("on main, clean"),
                _agent_message("All done"),
                _turn_completed(),
            ],
            rc=0, pid=24680, feed_stdin=True,
        )
        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_server.subprocess, "Popen", return_value=proc) as m_popen:
            _server._spawn_codex_run_thread(
                run_id="beta-cx",
                model="codex-mini",
                cwd=str(self.repo_dir),
                prompt_text="Research the fix",
                effort="medium",
                sender="beta_callback",
            )
            self.assertTrue(_wait_for(
                lambda: self.warm_send.called
                and "harness:beta-cx" not in _server._ACTIVE_PROVIDER_RUNS),
                "codex run never finished and notified parent")

        argv = list(m_popen.call_args.args[0])
        # wp-36c.15 (brg_3bf0cf5185): the default writable tier carries
        # ``--approve-for-me`` ALONE -- the installed codex CLI rejects
        # ``--sandbox`` together with it (exit_code 2), and the preset is what
        # grants workspace-write plus auto-approval. Plus `-C <cwd>` (AGY
        # parity); no --add-dir because the test sandbox configures no
        # additional dirs.
        self.assertEqual(argv, [
            "codex", "exec", "--skip-git-repo-check", "--json",
            "--approve-for-me",
            "-C", str(self.repo_dir),
            "-m", "gpt-6-luna", "-c", "model_reasoning_effort=medium", "-",
        ])
        self.assertTrue(_wait_for(lambda: proc.stdin.getvalue() == "Research the fix"),
                        "prompt was never written to codex stdin")
        self.launch_worker_mock.assert_not_called()

        meta = _read_json(self.runs_dir / "beta-cx.meta.json")
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["exit_code"], 0)
        self.assertEqual(meta["transport"], "codex_cli")
        self.assertEqual(meta["billing_source"], "plan")
        self.assertEqual(meta["billing_label"], "Codex Plan")
        self.assertEqual(meta["session_id"], CODEX_THREAD)
        self.assertEqual(meta["codex_thread_id"], CODEX_THREAD)
        self.assertEqual(meta["actual_model"], "gpt-6-luna")
        self.assertEqual(meta["pid"], 24680)
        # The seed meta merges, it is not replaced: the parent link survives.
        self.assertEqual(meta["parent_id"], "harness:alpha-cx")
        u = meta["usage"]["usage"]
        self.assertEqual(u["input_tokens"], 5)
        self.assertEqual(u["cache_read_input_tokens"], 1)
        self.assertEqual(u["output_tokens"], 3)
        self.assertEqual(u["output_tokens_details"]["thinking_tokens"], 0)

        events = _events_of(self.runs_dir, "beta-cx")
        self.assertEqual(events[0]["type"], "harness_user")
        self.assertEqual(events[0]["sender"], "beta_callback")
        self.assertEqual(events[0]["text"], "Research the fix")
        init = next(ev for ev in events if ev.get("type") == "system")
        self.assertEqual(init["subtype"], "init")
        self.assertEqual(init["session_id"], CODEX_THREAD)
        all_txt = json.dumps(events, ensure_ascii=False)
        self.assertIn("All done", all_txt)
        self.assertIn("Weighing the options", all_txt)
        self.assertIn("on main, clean", all_txt)
        tool_names = [
            b.get("name") for ev in events
            for b in ((ev.get("message") or {}).get("content") or [])
            if isinstance(b, dict) and b.get("type") == "tool_use"
        ]
        self.assertEqual(tool_names, ["Bash"])
        result_ev = next(ev for ev in events if ev.get("type") == "result")
        self.assertEqual(result_ev["subtype"], "success")
        self.assertFalse(result_ev["is_error"])
        self.assertEqual(result_ev["result"], "All done")
        self.assertEqual(result_ev["usage"]["input_tokens"], 5)
        msgs = self._messages()
        self.assertTrue(msgs and "[Beta Completed]" in msgs[-1], msgs)

    def test_resume_failure_retries_with_a_fresh_native_thread(self):
        self._alpha("alpha-rt")
        self._beta("beta-rt", parent_id="harness:alpha-rt", status="running")
        proc1 = _FakeProc(
            stdout_lines=(),
            stderr_text="error: no rollout found for thread %s" % STALE_THREAD,
            rc=1, pid=11111, feed_stdin=True,
        )
        proc2 = _FakeProc(
            stdout_lines=[
                _thread_started(NEW_THREAD),
                _agent_message("Fresh answer"),
                _turn_completed(),
            ],
            rc=0, pid=22222, feed_stdin=True,
        )
        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_server.subprocess, "Popen", side_effect=[proc1, proc2]) as m_popen, \
             mock.patch.object(_server, "_build_continuity_prompt",
                               return_value="CONTINUITY PROMPT") as m_cont:
            _server._spawn_codex_run_thread(
                run_id="beta-rt",
                model="codex-gpt",
                cwd=str(self.repo_dir),
                prompt_text="Turn 2",
                effort="high",
                existing_thread_id=STALE_THREAD,
                fallback_prompt_text="Fresh context please",
            )
            self.assertTrue(_wait_for(
                lambda: self.warm_send.called
                and "harness:beta-rt" not in _server._ACTIVE_PROVIDER_RUNS),
                "codex retry never finished")

        self.assertEqual(m_popen.call_count, 2)
        first_argv = list(m_popen.call_args_list[0].args[0])
        self.assertIn("resume", first_argv)
        self.assertEqual(first_argv[first_argv.index("resume") + 1], STALE_THREAD)
        second_argv = list(m_popen.call_args_list[1].args[0])
        self.assertNotIn("resume", second_argv)
        # wp-36c.12: the retry is a FRESH run -- `-C <cwd>`,
        # --skip-git-repo-check/--json leading, no resume verb. wp-36c.15: the
        # default writable tier carries --approve-for-me ALONE (the installed
        # CLI conflicts it with an explicit --sandbox).
        self.assertEqual(second_argv, [
            "codex", "exec", "--skip-git-repo-check", "--json",
            "--approve-for-me",
            "-C", str(self.repo_dir),
            "-m", "gpt-6.2-sol", "-c", "model_reasoning_effort=high", "-",
        ])
        self.assertTrue(_wait_for(lambda: proc2.stdin.getvalue() == "Fresh context please"),
                        "retry never received the fallback prompt on stdin")
        # fallback_prompt_text wins; the continuity build stays deferred.
        m_cont.assert_not_called()
        meta = _read_json(self.runs_dir / "beta-rt.meta.json")
        self.assertEqual(meta["status"], "done")
        self.assertEqual(meta["exit_code"], 0)
        self.assertEqual(meta["session_id"], NEW_THREAD)
        self.assertEqual(meta["codex_thread_id"], NEW_THREAD)
        self.assertEqual(meta["pid"], 22222)
        raw_events = (self.runs_dir / "beta-rt.events.jsonl").read_text(encoding="utf-8")
        self.assertIn("Previous codex thread not found", raw_events)
        self.assertIn("Fresh answer", raw_events)

    def test_turn_failed_marks_meta_failed_and_stays_on_plan_billing(self):
        self._alpha("alpha-tf")
        self._beta("beta-tf", parent_id="harness:alpha-tf", status="running")
        proc = _FakeProc(
            stdout_lines=[_thread_started(CODEX_THREAD), _turn_failed("stream disconnected")],
            rc=0, pid=33333,
        )
        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_server.subprocess, "Popen", return_value=proc):
            _server._spawn_codex_run_thread(
                run_id="beta-tf",
                model="codex-mini",
                cwd=str(self.repo_dir),
                prompt_text="hi",
            )
            self.assertTrue(_wait_for(
                lambda: self.warm_send.called
                and "harness:beta-tf" not in _server._ACTIVE_PROVIDER_RUNS),
                "failed codex run never notified parent")
        meta = _read_json(self.runs_dir / "beta-tf.meta.json")
        self.assertEqual(meta["status"], "failed")
        self.assertEqual(meta["exit_code"], 1)
        self.assertEqual(meta["billing_source"], "plan")
        self.assertEqual(meta["billing_label"], "Codex Plan")
        self.assertEqual(meta["session_id"], CODEX_THREAD)
        self.assertEqual(meta["codex_thread_id"], CODEX_THREAD)
        events = _events_of(self.runs_dir, "beta-tf")
        result_ev = next(ev for ev in events if ev.get("type") == "result")
        self.assertEqual(result_ev["subtype"], "error")
        self.assertTrue(result_ev["is_error"])
        self.assertEqual(result_ev["result"], "stream disconnected")
        msgs = self._messages()
        self.assertTrue(msgs and "[Beta Completed]" in msgs[-1], msgs)

    def test_missing_codex_binary_raises_oserror_and_never_spawns(self):
        self._beta("beta-nobin")
        with mock.patch.object(_providers, "_find_codex_bin", return_value=None), \
             mock.patch.object(_server.subprocess, "Popen") as m_popen:
            with self.assertRaises(OSError):
                _server._spawn_codex_run_thread(
                    run_id="beta-nobin",
                    model="codex-mini",
                    cwd=str(self.repo_dir),
                    prompt_text="hi",
                )
        m_popen.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertNotIn("harness:beta-nobin", _server._ACTIVE_PROVIDER_RUNS)
        # Nothing was launched: not even the first user event was written.
        self.assertFalse((self.runs_dir / "beta-nobin.events.jsonl").exists())


# ---------------------------------------------------------------------------
# wp-36c.9: `_spawn_codex_run_thread` carries `-p wolfeden` only when the
# synced block is visible in the codex config the child process reads.
# ---------------------------------------------------------------------------

class TestSpawnCodexRunThreadProfileFlag(_CodexTransportTestBase):
    """The base class pins ``CODEX_HOME`` at ``<tmp>/codex-home``; the flag
    follows whatever config sits there (or nowhere)."""

    def _plant(self):
        home = self.root / "codex-home"
        home.mkdir(parents=True, exist_ok=True)
        (home / "wolfeden.config.toml").write_text(_PROFILE_CONFIG_BODY, encoding="utf-8")

    def _spawn_and_capture_argv(self, run_id, **spawn_kwargs):
        self._alpha("alpha-" + run_id)
        self._beta(run_id, parent_id="harness:alpha-" + run_id, status="running")
        proc = _FakeProc(
            stdout_lines=[
                _thread_started(CODEX_THREAD),
                _agent_message("All done"),
                _turn_completed(),
            ],
            rc=0, pid=24680, feed_stdin=True,
        )
        with mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_server.subprocess, "Popen", return_value=proc) as m_popen:
            _server._spawn_codex_run_thread(
                run_id=run_id,
                model="codex-mini",
                cwd=str(self.repo_dir),
                prompt_text="Research the fix",
                effort="medium",
                sender="beta_callback",
                **spawn_kwargs,
            )
            self.assertTrue(_wait_for(
                lambda: self.warm_send.called
                and "harness:%s" % run_id not in _server._ACTIVE_PROVIDER_RUNS),
                "codex run never finished and notified parent")
        return list(m_popen.call_args.args[0])

    def test_planted_profile_carries_flag_and_keeps_explicit_overrides(self):
        self._plant()
        argv = self._spawn_and_capture_argv("beta-pf")
        # wp-36c.12 shape (explicit -C cwd, no --add-dir in the bare sandbox)
        # with the wp-36c.9 profile flag right after `exec`.
        self.assertEqual(argv, [
            "codex", "exec", "-p", "wolfeden", "--skip-git-repo-check", "--json",
            "--approve-for-me", "-C", str(self.repo_dir),
            "-m", "gpt-6-luna", "-c", "model_reasoning_effort=medium", "-",
        ])

    def test_absent_profile_keeps_argv_byte_identical(self):
        argv = self._spawn_and_capture_argv("beta-nopf")
        self.assertNotIn("-p", argv)
        self.assertEqual(argv, [
            "codex", "exec", "--skip-git-repo-check", "--json",
            "--approve-for-me", "-C", str(self.repo_dir),
            "-m", "gpt-6-luna", "-c", "model_reasoning_effort=medium", "-",
        ])

    def test_resume_carries_the_flag_before_the_resume_subcommand(self):
        self._plant()
        argv = self._spawn_and_capture_argv(
            "beta-pfr", existing_thread_id=CODEX_THREAD)
        self.assertIn("resume", argv)
        self.assertEqual(argv[:4], ["codex", "exec", "-p", "wolfeden"])
        # wp-4y0.32/wp-36c.15 ordering: the exec-level profile flag and the
        # approval preset precede `resume`; -C too (wp-36c.12);
        # --skip-git-repo-check/--json follow the thread id there.
        self.assertLess(argv.index("-p"), argv.index("resume"))
        self.assertLess(argv.index("--approve-for-me"), argv.index("resume"))
        self.assertLess(argv.index("-C"), argv.index("resume"))
        self.assertEqual(argv[argv.index("resume") + 1], CODEX_THREAD)
        self.assertGreater(argv.index("--skip-git-repo-check"), argv.index("resume"))
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6-luna")


# ---------------------------------------------------------------------------
# 1/2. _execute_launch() codex_cli branch (native dispatch, hard 503)
# ---------------------------------------------------------------------------

class TestExecuteLaunchCodexBranch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cwd_dir = self.root / "work"
        self.cwd_dir.mkdir(parents=True, exist_ok=True)
        self._stack = contextlib.ExitStack()
        stack = self._stack.enter_context
        stack(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        stack(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        stack(mock.patch.object(
            _server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": True}))
        stack(mock.patch.object(_server, "_compute_spend_guard_stale", return_value={}))
        stack(mock.patch.object(
            _server._basalt_slots, "read_active_engine_mode", return_value=("quality", False)))
        stack(mock.patch.object(
            _server._providers, "resolve_execution_route", return_value=dict(ROUTE_CODEX)))
        stack(mock.patch.object(_server, "_record_launch_event", return_value=None))
        # Zero-OpenRouter assertion points: neither may run for a codex route.
        self.m_launch_worker = stack(mock.patch.object(
            _server, "_launch_worker", return_value=mock.Mock(pid=2)))
        self.m_warm_send = stack(mock.patch.object(_server._WARM_POOL, "send_message"))
        self.addCleanup(self._stack.close)
        self.addCleanup(self._tmp.cleanup)

    def _launch(self):
        return _server._execute_launch({
            "model": "codex-mini",
            "cwd": str(self.cwd_dir),
            "permission_mode": "acceptEdits",
            "prompt": "do work",
            "tier": "pup",
        })

    def test_codex_route_launches_native_cli_and_persists_transport_meta(self):
        with mock.patch.object(
                _server, "_spawn_codex_run_thread", return_value=mock.Mock(pid=7)) as m_spawn:
            code, body = self._launch()
        self.assertEqual(code, 202, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["id"], "harness:%s" % body["run_id"])
        self.assertEqual(body["model"], "codex-mini")
        self.assertEqual(body["preflight"]["transport"], "codex_cli")
        m_spawn.assert_called_once()
        kwargs = m_spawn.call_args.kwargs
        self.assertEqual(kwargs["run_id"], body["run_id"])
        self.assertEqual(kwargs["model"], "codex-mini")
        self.assertEqual(kwargs["cwd"], str(self.cwd_dir))
        self.assertIn("do work", kwargs["prompt_text"])
        self.assertEqual(kwargs["permission_mode"], "acceptEdits")
        seed = kwargs["meta_updates"]
        self.assertEqual(seed["transport"], "codex_cli")
        self.assertEqual(seed["billing_source"], "plan")
        self.assertEqual(seed["billing_label"], "Codex Plan")
        # Zero OpenRouter: neither the cold worker nor the warm pool ran.
        self.m_launch_worker.assert_not_called()
        self.m_warm_send.assert_not_called()
        meta = _read_json(self.runs_dir / ("%s.meta.json" % body["run_id"]))
        self.assertEqual(meta["transport"], "codex_cli")
        self.assertEqual(meta["billing_source"], "plan")
        self.assertEqual(meta["billing_label"], "Codex Plan")
        self.assertEqual(meta["status"], "running")
        self.assertEqual(meta["actual_model"], "codex-mini")

    def test_missing_codex_binary_is_a_hard_503_not_an_openrouter_fallback(self):
        with mock.patch.object(_providers, "_find_codex_bin", return_value=None):
            code, body = self._launch()
        self.assertEqual(code, 503, body)
        self.assertEqual(body["code"], "codex_cli_unavailable")
        self.assertIn("codex CLI unavailable", body["error"])
        self.m_launch_worker.assert_not_called()
        self.m_warm_send.assert_not_called()


# ---------------------------------------------------------------------------
# 6. Reply path (_post_reply) codex_cli branch
# ---------------------------------------------------------------------------

class TestReplyPathCodexBranch(_CodexTransportTestBase):
    def _reply(self, run_id, message="Turn 2 please"):
        handler = _FakeHandler()
        handler._post_reply("harness:%s" % run_id, {"message": message})
        self.assertTrue(_wait_for(lambda: bool(handler.responses)), "no response recorded")
        return handler.responses[0]

    def test_reply_on_a_codex_thread_resumes_native_and_never_touches_openrouter(self):
        self._alpha("alpha-rc")
        self._beta("beta-rc", parent_id="harness:alpha-rc")
        with mock.patch.object(
                _server, "_spawn_codex_run_thread", return_value=mock.Mock(pid=7)) as m_spawn, \
             mock.patch.object(_server, "_build_continuity_prompt",
                               return_value="CONTINUITY PROMPT") as m_cont:
            status, body = self._reply("beta-rc")
        self.assertEqual(status, 202, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["id"], "harness:beta-rc")
        self.assertEqual(body["preflight"]["transport"], "codex_cli")
        m_spawn.assert_called_once()
        kwargs = m_spawn.call_args.kwargs
        self.assertEqual(kwargs["run_id"], "beta-rc")
        self.assertEqual(kwargs["model"], "codex-mini")
        self.assertEqual(kwargs["cwd"], str(self.repo_dir))
        self.assertEqual(kwargs["existing_thread_id"], CODEX_THREAD)
        self.assertEqual(kwargs["prompt_text"], "Turn 2 please")
        self.assertEqual(kwargs["display_text"], "Turn 2 please")
        self.assertIsNone(kwargs["fallback_prompt_text"])
        # The thread exists: no continuity build, no OpenRouter, no warm worker.
        m_cont.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_reply_without_a_codex_thread_builds_the_continuity_prompt(self):
        self._alpha("alpha-nc")
        self._beta("beta-nc", parent_id="harness:alpha-nc",
                   session_id=None, codex_thread_id=None)
        with mock.patch.object(
                _server, "_spawn_codex_run_thread", return_value=mock.Mock(pid=8)) as m_spawn, \
             mock.patch.object(_server, "_build_continuity_prompt",
                               return_value="CONTINUITY PROMPT") as m_cont:
            status, body = self._reply("beta-nc", message="Fresh start")
        self.assertEqual(status, 202, body)
        m_cont.assert_called()
        kwargs = m_spawn.call_args.kwargs
        self.assertIsNone(kwargs["existing_thread_id"])
        self.assertEqual(kwargs["prompt_text"], "CONTINUITY PROMPT")
        self.assertEqual(kwargs["fallback_prompt_text"], "CONTINUITY PROMPT")
        self.assertEqual(kwargs["display_text"], "Fresh start")
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_reply_to_a_busy_codex_session_is_a_409(self):
        self._beta("beta-busy")
        real_busy = _server._is_session_busy

        def busy_only_target(sid, *args, **kwargs):
            if str(sid or "").strip() == "harness:beta-busy":
                return True
            return real_busy(sid, *args, **kwargs)

        with mock.patch.object(
                _server, "_spawn_codex_run_thread", return_value=mock.Mock(pid=9)) as m_spawn, \
             mock.patch.object(_server, "_is_session_busy", side_effect=busy_only_target):
            status, body = self._reply("beta-busy", message="hello")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["code"], "session_busy")
        m_spawn.assert_not_called()
        self.launch_worker_mock.assert_not_called()

    def test_reply_with_missing_codex_binary_is_a_hard_503(self):
        self._beta("beta-nobin-r")
        with mock.patch.object(_providers, "_find_codex_bin", return_value=None):
            status, body = self._reply("beta-nobin-r", message="hello")
        self.assertEqual(status, 503, body)
        self.assertEqual(body["code"], "codex_cli_unavailable")
        self.assertIn("codex CLI unavailable", body["error"])
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)


# ---------------------------------------------------------------------------
# 7. wp-4y0.30: paid-route gate on the automated delivery paths
# ---------------------------------------------------------------------------

class TestBridgeDeliveryPaidRouteGate(_CodexTransportTestBase):
    """``_deliver_bridge_message_to_thread`` mirrors the launch/reply policy
    gate: a ``blocked`` or unconfirmed paid-API route returns ``(False, reason)``
    before ANY spawn, warm-pool send or ``_launch_worker`` billing call."""

    def _deliver(self, run_id):
        return _server._deliver_bridge_message_to_thread(
            "harness:%s" % run_id, "[Bridge] Paid-route probe"
        )

    def test_blocked_route_returns_the_policy_reason_and_spawns_nothing(self):
        self._beta("beta-brk")
        with mock.patch.object(
                _providers, "resolve_execution_route", return_value=dict(ROUTE_BLOCKED)), \
             mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex, \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
            ok, err = self._deliver("beta-brk")
        self.assertFalse(ok)
        self.assertEqual(err, ROUTE_BLOCKED["reason"])
        m_codex.assert_not_called()
        m_agy.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_blocked_route_without_a_reason_uses_the_default(self):
        self._beta("beta-brk2")
        route = dict(ROUTE_BLOCKED)
        route["reason"] = ""
        with mock.patch.object(_providers, "resolve_execution_route", return_value=route), \
             mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex, \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
            ok, err = self._deliver("beta-brk2")
        self.assertFalse(ok)
        self.assertEqual(err, "routing_blocked: Routing blocked by policy")
        m_codex.assert_not_called()
        m_agy.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_confirm_required_route_returns_the_warning_and_spawns_nothing(self):
        self._beta("beta-cfm")
        with mock.patch.object(
                _providers, "resolve_execution_route", return_value=dict(ROUTE_CONFIRM)), \
             mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex, \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
            ok, err = self._deliver("beta-cfm")
        self.assertFalse(ok)
        self.assertEqual(err, ROUTE_CONFIRM["warning"])
        m_codex.assert_not_called()
        m_agy.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_confirm_required_route_without_a_warning_uses_the_default(self):
        self._beta("beta-cfm2")
        route = dict(ROUTE_CONFIRM)
        route["warning"] = ""
        with mock.patch.object(_providers, "resolve_execution_route", return_value=route), \
             mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex, \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
            ok, err = self._deliver("beta-cfm2")
        self.assertFalse(ok)
        self.assertEqual(
            err,
            "api_fallback_confirm_required: Confirmation required before "
            "falling back to paid OpenRouter API credits",
        )
        m_codex.assert_not_called()
        m_agy.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_blocked_route_cold_branch_never_calls_launch_worker(self):
        # Negative control with warm_sessions_enabled=False so the cold
        # `_launch_worker` path would otherwise be exercised.
        self._beta("beta-brk-cold")
        with mock.patch.object(
                _server, "_read_wolfeden_config",
                return_value={"warm_sessions_enabled": False}), \
             mock.patch.object(
                _providers, "resolve_execution_route", return_value=dict(ROUTE_CONFIRM)), \
             mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex, \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
            ok, err = self._deliver("beta-brk-cold")
        self.assertFalse(ok)
        self.assertEqual(err, ROUTE_CONFIRM["warning"])
        m_codex.assert_not_called()
        m_agy.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_an_unblocked_codex_route_still_spawns_the_native_cli(self):
        # Control: the gate must not fire on the normal stage-1 codex route.
        self._beta("beta-gate-ok")
        with mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex:
            ok, err = self._deliver("beta-gate-ok")
        self.assertTrue(ok, err)
        m_codex.assert_called_once()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)


class TestCallbackDeliveryPaidRouteGate(_CodexTransportTestBase):
    """``_deliver_parent_callback_to_thread`` enforces the same gate BEFORE
    ``_update_harness_meta_atomic`` mutates the parent meta, and the queued
    drain consumes a policy-blocked callback exactly once (no requeue loop,
    no warm-pool billing)."""

    CALLBACK = "[Beta Completed]\n- Beta: pup wp-test finished"

    def test_blocked_route_returns_reason_before_touching_the_parent_meta(self):
        self._alpha("alpha-cb-brk")
        meta_path = self.runs_dir / "alpha-cb-brk.meta.json"
        before = _read_json(meta_path)
        with mock.patch.object(
                _providers, "resolve_execution_route", return_value=dict(ROUTE_BLOCKED)), \
             mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex, \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
            ok, err = _server._deliver_parent_callback_to_thread(
                "harness:alpha-cb-brk", self.CALLBACK, sender="beta_callback"
            )
        self.assertFalse(ok)
        self.assertEqual(err, ROUTE_BLOCKED["reason"])
        after = _read_json(meta_path)
        self.assertEqual(after, before)
        self.assertNotIn("last_turn_sender", after)
        self.assertNotIn("triggered_by_callback", after)
        m_codex.assert_not_called()
        m_agy.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_confirm_required_route_returns_the_warning_and_spawns_nothing(self):
        self._alpha("alpha-cb-cfm")
        meta_path = self.runs_dir / "alpha-cb-cfm.meta.json"
        before = _read_json(meta_path)
        with mock.patch.object(
                _providers, "resolve_execution_route", return_value=dict(ROUTE_CONFIRM)), \
             mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex, \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
            ok, err = _server._deliver_parent_callback_to_thread(
                "harness:alpha-cb-cfm", self.CALLBACK, sender="beta_callback"
            )
        self.assertFalse(ok)
        self.assertEqual(err, ROUTE_CONFIRM["warning"])
        self.assertEqual(_read_json(meta_path), before)
        m_codex.assert_not_called()
        m_agy.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_drain_consumes_a_policy_blocked_callback_exactly_once(self):
        parent_id = "harness:alpha-cb-drain"
        self._alpha("alpha-cb-drain")
        item = {
            "child_id": "harness:beta-cb-drain",
            "parent_id": parent_id,
            "turn_seq": 1,
            "finished_at": FIN_TS,
            "message": self.CALLBACK,
            "sender": "beta_callback",
            "status": "done",
        }
        enq = _server._enqueue_parent_callback(parent_id, item, attempt_drain=False)
        self.assertEqual(enq["queued"], 1, enq)
        with mock.patch.object(
                _providers, "resolve_execution_route", return_value=dict(ROUTE_BLOCKED)), \
             mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex, \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
            drained = _server._drain_parent_callback_queue(parent_id)
        # Consumed (not requeued in a loop), AND the policy rejection is
        # surfaced on both the return dict, parent meta, and parent events log
        # instead of being dropped silently.
        self.assertEqual(
            drained,
            {"drained": 0, "queued": 0, "blocked_reason": ROUTE_BLOCKED["reason"]},
            drained,
        )
        self.assertNotIn(parent_id, _server._PARENT_WAKE_QUEUES)
        parent_meta = _read_json(self.runs_dir / "alpha-cb-drain.meta.json")
        self.assertEqual(
            parent_meta.get("last_callback_blocked_reason"),
            ROUTE_BLOCKED["reason"],
        )
        self.assertEqual(
            parent_meta.get("last_callback_blocked_child"),
            "harness:beta-cb-drain",
        )
        self.assertTrue(parent_meta.get("last_callback_blocked_at"))
        ev_lines = [
            json.loads(ln)
            for ln in (self.runs_dir / "alpha-cb-drain.events.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        blocked_evs = [ev for ev in ev_lines if ev.get("subtype") == "callback_blocked"]
        self.assertEqual(len(blocked_evs), 1, ev_lines)
        self.assertEqual(blocked_evs[0].get("reason"), ROUTE_BLOCKED["reason"])
        m_codex.assert_not_called()
        m_agy.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_cold_branch_confirm_required_never_calls_launch_worker(self):
        self._alpha("alpha-cb-cold")
        with mock.patch.object(
                _server, "_read_wolfeden_config",
                return_value={"warm_sessions_enabled": False}), \
             mock.patch.object(
                _providers, "resolve_execution_route", return_value=dict(ROUTE_CONFIRM)), \
             mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex, \
             mock.patch.object(_server, "_spawn_agy_run_thread") as m_agy:
            ok, err = _server._deliver_parent_callback_to_thread(
                "harness:alpha-cb-cold", self.CALLBACK, sender="beta_callback"
            )
        self.assertFalse(ok)
        self.assertEqual(err, ROUTE_CONFIRM["warning"])
        m_codex.assert_not_called()
        m_agy.assert_not_called()
        self.launch_worker_mock.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 0)

    def test_an_unblocked_callback_still_delivers_and_stamps_the_meta(self):
        # Control: the gate must not fire on the normal Claude Plan route.
        self._alpha("alpha-cb-ok")
        with mock.patch.object(_server, "_spawn_codex_run_thread") as m_codex:
            ok, err = _server._deliver_parent_callback_to_thread(
                "harness:alpha-cb-ok", self.CALLBACK, sender="beta_callback"
            )
        self.assertTrue(ok, err)
        m_codex.assert_not_called()
        self.assertEqual(self.warm_send.call_count, 1)
        meta = _read_json(self.runs_dir / "alpha-cb-ok.meta.json")
        self.assertEqual(meta.get("last_turn_sender"), "beta_callback")
        self.assertEqual(meta.get("notify_armed"), False)


class TestCodexResumeFailedMatcher(unittest.TestCase):
    """wp-4y0.30: ``_codex_resume_failed`` recognises codex-specific missing
    thread/rollout/session markers only — generic tool errors must never drop
    the Codex session."""

    def test_missing_thread_rollout_and_session_markers_match(self):
        for txt in (
            "error: no rollout found for thread %s" % STALE_THREAD,
            "rollout not found",
            "unknown thread: %s" % STALE_THREAD,
            "invalid thread id",
            "missing thread record for %s" % STALE_THREAD,
            "thread not found",
            "session not found",
            "conversation not found",
            "thread does not exist",
            "session does not exist",
        ):
            self.assertTrue(_server._codex_resume_failed(txt), txt)

    def test_thread_session_rollout_paired_with_missing_phrases_match(self):
        for txt in (
            "Error: the rollout file was not found on disk",
            "Resume failed: the session record is missing from the store",
            "Thread t-8f3a2b is unknown to this codex home",
            "The conversation was not found in the rollout index",
        ):
            self.assertTrue(_server._codex_resume_failed(txt), txt)

    def test_generic_tool_errors_never_drop_the_session(self):
        for txt in (
            "file 'foo.py' not found",
            "command not found",
            "directory does not exist",
            "path /tmp/bar does not exist",
            "Error: ENOENT: no such file or directory, open 'missing.py'",
            "bash: line 1: pytest: command not found",
            "npm ERR! could not determine executable to run",
            "module 'session_helper' not found",
            "tool threadsafe-runner not installed",
            "session token not found in keychain",
            "thread pool missing worker slot",
        ):
            self.assertFalse(_server._codex_resume_failed(txt), txt)

    def test_empty_input_is_false(self):
        self.assertFalse(_server._codex_resume_failed(None))
        self.assertFalse(_server._codex_resume_failed(""))


class TestPupOpenaiKeyGating(_CodexTransportTestBase):
    """wp-4y0.30: ``_spawn_codex_run_thread`` re-allows ``OPENAI_API_KEY`` for
    a credential-less Pup ONLY when the resolved provider is codex — mirroring
    providers.py's pup scrub policy ``allow_openai_key=(prov == "codex")``."""

    def _spawn_pup_and_capture_env(self, run_id, model):
        self._harness_meta(run_id, role="pup", label="Pup: env probe",
                           status="running", model=model)
        proc = _FakeProc(
            stdout_lines=[_thread_started(NEW_THREAD), _agent_message("ok"), _turn_completed()],
            rc=0, pid=55555, feed_stdin=True,
        )
        with mock.patch.dict(os.environ, {
                "OPENAI_API_KEY": "sk-test-openai-key",
                "ANTHROPIC_API_KEY": "sk-ant-test-key",
                "OPENROUTER_API_KEY": "sk-or-test-key",
                "GEMINI_API_KEY": "test-gemini-key",
             }), \
             mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_server.subprocess, "Popen", return_value=proc) as m_popen:
            _server._spawn_codex_run_thread(
                run_id=run_id,
                model=model,
                cwd=str(self.repo_dir),
                prompt_text="env probe",
            )
            self.assertTrue(_wait_for(
                lambda: "harness:%s" % run_id not in _server._ACTIVE_PROVIDER_RUNS),
                "pup codex run never finished")
            env = dict(m_popen.call_args.kwargs["env"])
        return env

    def test_provider_policy_parity_only_codex_models_keep_the_openai_key(self):
        # The reference policy in providers.py gates the pup re-allow on the
        # resolved provider: `allow_openai_key=(prov == "codex")`.
        self.assertEqual(_providers.provider_for_model("codex-mini"), "codex")
        self.assertEqual(_providers.provider_for_model("codex-gpt"), "codex")
        self.assertEqual(_providers.provider_for_model("codex-astra"), "codex")
        self.assertEqual(_providers.provider_for_model("deepseek"), "openrouter")

    def test_codex_pup_keeps_the_openai_key_and_loses_the_other_vendor_keys(self):
        env = self._spawn_pup_and_capture_env("pup-env-codex", "codex-mini")
        self.assertEqual(env.get("OPENAI_API_KEY"), "sk-test-openai-key")
        for key in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY"):
            self.assertNotIn(key, env)

    def test_non_codex_pup_model_never_inherits_the_openai_key(self):
        env = self._spawn_pup_and_capture_env("pup-env-deepseek", "deepseek")
        for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY"):
            self.assertNotIn(key, env)


class TestPupCodexHomePreservation(_CodexTransportTestBase):
    """wp-4y0.32: the credential-less Pup sandbox must not break codex-cli auth.

    ``_spawn_codex_run_thread`` points ``CODEX_HOME`` at the real host
    ``~/.codex`` for a codex-provider Pup (codex-cli reads the ChatGPT Plus
    OAuth ``auth.json`` from there, which the sandbox home lacks) -- only when
    it is not already set and the host directory exists. A non-codex Pup never
    inherits a ``CODEX_HOME`` at all.
    """

    def _spawn_pup_and_capture_env(self, run_id, model, *, host_has_codex_dir=True,
                                   env_codex_home=""):
        self._harness_meta(run_id, role="pup", label="Pup: CODEX_HOME probe",
                           status="running", model=model)
        host_home = self.root / "host-home"
        host_home.mkdir(parents=True, exist_ok=True)
        if host_has_codex_dir:
            (host_home / ".codex").mkdir(parents=True, exist_ok=True)
        proc = _FakeProc(
            stdout_lines=[_thread_started(NEW_THREAD), _agent_message("ok"), _turn_completed()],
            rc=0, pid=55556, feed_stdin=True,
        )
        with mock.patch.dict(os.environ, {
                "OPENAI_API_KEY": "sk-test-openai-key",
                "ANTHROPIC_API_KEY": "sk-ant-test-key",
                "OPENROUTER_API_KEY": "sk-or-test-key",
                "GEMINI_API_KEY": "test-gemini-key",
                # Deterministic regardless of the real host env: "" means unset.
                "CODEX_HOME": env_codex_home,
             }), \
             mock.patch.object(pathlib.Path, "home", return_value=host_home), \
             mock.patch.object(_providers, "_find_codex_bin", return_value="codex"), \
             mock.patch.object(_server.subprocess, "Popen", return_value=proc) as m_popen:
            _server._spawn_codex_run_thread(
                run_id=run_id,
                model=model,
                cwd=str(self.repo_dir),
                prompt_text="CODEX_HOME probe",
            )
            self.assertTrue(_wait_for(
                lambda: "harness:%s" % run_id not in _server._ACTIVE_PROVIDER_RUNS),
                "pup codex run never finished")
            env = dict(m_popen.call_args.kwargs["env"])
        return env, host_home

    def test_codex_pup_gets_codex_home_pointing_at_the_real_host_dir(self):
        env, host_home = self._spawn_pup_and_capture_env("pup-home-codex", "codex-mini")
        self.assertEqual(env.get("CODEX_HOME"), str(host_home / ".codex"))

    def test_codex_pup_without_a_host_codex_dir_leaves_codex_home_unset(self):
        env, _host = self._spawn_pup_and_capture_env("pup-home-nodir", "codex-gpt",
                                                     host_has_codex_dir=False)
        self.assertFalse(str(env.get("CODEX_HOME") or "").strip())

    def test_codex_pup_preserves_a_preexisting_codex_home(self):
        custom = str(self.root / "custom-codex-home")
        env, _host = self._spawn_pup_and_capture_env("pup-home-pre", "codex-mini",
                                                     env_codex_home=custom)
        self.assertEqual(env.get("CODEX_HOME"), custom)

    def test_non_codex_pup_never_inherits_a_codex_home(self):
        stale = str(self.root / "stale-codex-home")
        env, _host = self._spawn_pup_and_capture_env("pup-home-deepseek", "deepseek",
                                                     env_codex_home=stale)
        self.assertNotIn("CODEX_HOME", env)


if __name__ == "__main__":
    unittest.main()