"""Hermetic regression tests for #den tracked child launches, Neon Extra High routing,
parent wake callbacks, and Rule #8 visible child audit trail guidance (wp-4y0.14).
"""

import contextlib
import http.client
import io
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import agy_reaper as _agy_reaper  # noqa: E402
import antigravity_store as _agy_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


def _wait_for(predicate, timeout=8.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def _read_json(path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


def _write_json(path, data):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


class _SnapshotStdout:
    """Fake stdout stream that captures child meta.json before `init`/`result` arrive."""

    def __init__(self, lines, *, before_first_line=None):
        self._lines = list(lines)
        self._before_first_line = before_first_line
        self._emitted = False

    def __iter__(self):
        for line in self._lines:
            if not self._emitted:
                self._emitted = True
                if self._before_first_line is not None:
                    self._before_first_line()
            yield line

    def close(self):
        return None


class _FakeAgyProc:
    """Stand-in subprocess.Popen object for `agy -p --output-format stream-json`."""

    def __init__(self, lines, *, pid=34567, before_first_line=None):
        self.pid = pid
        self.stdout = _SnapshotStdout(lines, before_first_line=before_first_line)
        self.stderr = io.StringIO("")
        self.stdin = None

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return 0


class TestNeonXhighRoutingAndModelAcceptance(unittest.TestCase):
    """Exact model/effort resolution for Gemini 4 Neon Extra High."""

    def _native_agy_ready(self):
        return {
            "claude": {"installed": False, "authenticated": False},
            "agy": {"installed": True, "authenticated": True, "detail": "signed in"},
            "codex": {"installed": False, "authenticated": False},
        }

    def test_is_supported_model_id_accepts_neon_variants_and_rejects_bogus(self):
        for model_id in (
            "gemini-4-neon",
            "gemini-4-neon-low",
            "gemini-4-neon-medium",
            "gemini-4-neon-high",
            "gemini-4-neon-xhigh",
        ):
            with self.subTest(model_id=model_id):
                self.assertTrue(_providers.is_supported_model_id(model_id))
        for bad_id in (
            "gemini-4-neon-ultra",
            "gemini-4-neon-max",
            "gemini-4-neon-bogus",
            "gemini-4-neon-",
        ):
            with self.subTest(bad_id=bad_id):
                self.assertFalse(_providers.is_supported_model_id(bad_id))

    def test_resolve_execution_route_neon_xhigh_via_alias_and_effort(self):
        with mock.patch.object(_providers, "_has_module", return_value=False):
            route = _providers.resolve_execution_route(
                "antigravity-pro",
                native_status=self._native_agy_ready(),
                ccr_status={"installed": False},
                local_status={},
                effort="xhigh",
            )
        self.assertEqual(route["transport"], "agy_cli")
        self.assertEqual(route["resolved_route"], "gemini-4-neon-xhigh")
        self.assertEqual(route["billing_source"], "plan")
        self.assertFalse(route["blocked"])

    def test_resolve_execution_route_direct_gemini_4_neon_xhigh(self):
        with mock.patch.object(_providers, "_has_module", return_value=False):
            route = _providers.resolve_execution_route(
                "gemini-4-neon-xhigh",
                native_status=self._native_agy_ready(),
                ccr_status={"installed": False},
                local_status={},
            )
        self.assertEqual(route["transport"], "agy_cli")
        self.assertEqual(route["resolved_route"], "gemini-4-neon-xhigh")
        self.assertEqual(route["billing_source"], "plan")
        self.assertFalse(route["blocked"])

    def test_resolve_agy_model_accepts_direct_gemini_4_neon_alias(self):
        self.assertEqual(_providers.resolve_agy_model("gemini-4-neon", effort="xhigh"), "gemini-4-neon-xhigh")
        self.assertEqual(_providers.resolve_agy_model("gemini-4-neon-xhigh"), "gemini-4-neon-xhigh")
        self.assertEqual(_providers.resolve_agy_model("antigravity-pro", effort="xhigh"), "gemini-4-neon-xhigh")

    def test_expected_transports_and_run_provider_prompt_recognize_gemini_4_neon(self):
        for model_id in ("gemini-4-neon", "gemini-4-neon-low", "gemini-4-neon-high", "gemini-4-neon-xhigh"):
            with self.subTest(model_id=model_id):
                self.assertEqual(_providers.expected_transports_for_model(model_id), ("agy_cli", "sdk"))
        fake_proc = mock.Mock(
            returncode=0,
            stdout=json.dumps({"status": "SUCCESS", "response": "neon ok", "conversation_id": "11111111-2222-3333-4444-555555555555"}),
            stderr="",
        )
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str, \
             mock.patch.object(_providers, "_try_antigravity_sdk", return_value=None), \
             mock.patch.object(_providers, "probe_native_cli_status", return_value=self._native_agy_ready()), \
             mock.patch.object(_providers, "_find_agy_bin", return_value="agy"), \
             mock.patch.object(_providers._permissions, "get_effective_additional_dirs", return_value=()), \
             mock.patch.object(_providers.subprocess, "run", return_value=fake_proc) as m_run:
            res = _providers.run_provider_prompt(
                "gemini-4-neon-xhigh",
                "Check status",
                cwd=tmp_str,
                permission_mode="plan",
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["transport"], "agy_cli")
        cmd = m_run.call_args[0][0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-neon-xhigh")
        self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
        self.assertNotIn("--dangerously-skip-permissions", cmd)

    def test_execute_launch_seeds_neon_xhigh_resolved_and_actual_model(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            tmp = pathlib.Path(tmp_str)
            runs_dir = tmp / "runs"
            repo = tmp / "repo"
            runs_dir.mkdir(parents=True)
            repo.mkdir(parents=True)
            captured = {}

            def _fake_spawn(**kwargs):
                captured.update(kwargs)

            with contextlib.ExitStack() as stack:
                stack.enter_context(mock.patch.object(_server, "RUNS_DIR", runs_dir))
                stack.enter_context(mock.patch.object(_server, "_compute_spend_guard_stale", return_value={}))
                stack.enter_context(mock.patch.object(_server, "_read_wolfeden_config", return_value={"warm_sessions_enabled": False}))
                stack.enter_context(mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None))
                stack.enter_context(mock.patch.object(_server, "_record_launch_event", return_value=None))
                stack.enter_context(mock.patch.object(_server, "_spawn_agy_run_thread", side_effect=_fake_spawn))
                stack.enter_context(mock.patch.object(_providers, "_has_module", return_value=False))
                stack.enter_context(mock.patch.object(
                    _providers,
                    "probe_native_cli_status",
                    return_value=self._native_agy_ready(),
                ))
                stack.enter_context(mock.patch.object(_providers, "_load_ccr_status_safe", return_value={"installed": False}))
                status, body = _server._execute_launch({
                    "model": "antigravity-pro",
                    "effort": "xhigh",
                    "cwd": str(repo),
                    "permission_mode": "plan",
                    "tier": "pup",
                    "label": "Seed Check",
                    "prompt": "Audit",
                    "inject_session_context": False,
                })

            self.assertEqual(status, 202, body)
            self.assertEqual(body["preflight"]["resolved_route"], "gemini-4-neon-xhigh")
            seeded = _read_json(runs_dir / f"{body['run_id']}.meta.json")
            self.assertEqual(seeded["resolved_model"], "gemini-4-neon-xhigh")
            self.assertEqual(seeded["actual_model"], "gemini-4-neon-xhigh")
            self.assertEqual(captured.get("effort"), "xhigh")
            self.assertEqual(captured.get("permission_mode"), "plan")


class TestShouldNotifyParentDenLead(unittest.TestCase):
    """`_should_notify_parent` wakes raw `role: den_lead` parent seats by default."""

    def test_den_lead_parent_notified_by_default_and_respects_opt_out(self):
        parent = {"id": "harness:den-seat", "role": "den_lead", "source": "harness"}
        child_default = {
            "id": "harness:child-1",
            "run_id": "child-1",
            "role": "pup",
            "notify_parent_on_done": None,
        }
        allowed, reason = _server._should_notify_parent(child_default, parent, cfg={"archived_ids": []})
        self.assertEqual((allowed, reason), (True, "ok"))

        child_opt_out = dict(child_default, notify_parent_on_done=False)
        allowed_out, reason_out = _server._should_notify_parent(child_opt_out, parent, cfg={"archived_ids": []})
        self.assertEqual((allowed_out, reason_out), (False, "opted_out"))


class TestStandingRuleAndDenPreamble(unittest.TestCase):
    """Rule #8 visible child audit trail wording & mention-routing safety."""

    def test_alpha_standing_rule_notice_has_rule_8_and_no_at_or_wolfe(self):
        notice = _server._ALPHA_STANDING_RULE_NOTICE
        self.assertIn("Visible Child Audit Trail (Rule #8)", notice)
        self.assertIn("invoke_subagent", notice)
        self.assertIn("/api/runs/launch", notice)
        self.assertIn("parent_id", notice)
        self.assertIn("howl run --parent", notice)
        self.assertNotIn("@", notice)
        self.assertNotIn("wolfe", notice.lower())

    def test_den_lead_seat_preamble_requires_tracked_plan_children(self):
        preamble = _server._build_den_lead_seat_preamble(
            {"alpha_handle": "denlead", "model_stack_id": "claude"},
            {"name": "Den Lead", "handle": "denlead"},
        )
        self.assertIn("invoke_subagent", preamble)
        self.assertIn("/api/runs/launch", preamble)
        self.assertIn("parent_id=$WOLFEDEN_THREAD_ID", preamble)
        self.assertIn("permission_mode='plan'", preamble)
        self.assertIn("tier='pup'", preamble)
        self.assertNotIn("@", preamble)


class TestDenTrackedChildLaunchLifecycle(unittest.TestCase):
    """End-to-end hermetic HTTP lifecycle for #den tracked read-only Neon XHigh children."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = pathlib.Path(self._tmp.name)
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.den_lead_path = self.tmp / "den-lead.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.config_path = self.tmp / "wolfeden.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.claude_projects = self.tmp / "claude-projects"
        self.runs_dir = self.tmp / "runs"
        self.repo_a = self.tmp / "repo-alpha"
        self.repo_human = self.tmp / "repo-human"
        self.outside_cwd = self.tmp / "outside-cwd"
        for d in (self.claude_projects, self.runs_dir, self.repo_a, self.repo_human, self.outside_cwd):
            d.mkdir(parents=True, exist_ok=True)
        (self.repo_a / ".git").mkdir()

        _write_json(self.config_path, {
            "default_cwd": str(self.repo_a),
            "warm_sessions_enabled": True,
            "archived_ids": [],
            "pinned_ids": [],
            "auto_archive_pups": False,
        })
        _write_json(self.alphas_path, {
            "alphas": [
                {"handle": "sara", "name": "Sara", "model": "claude-opus", "pack_id": "claude"},
                {"handle": "lead-a", "name": "Lead A", "model": "claude-opus", "pack_id": "claude"},
            ]
        })

        self.prev_name_map = dict(_server._SESSION_NAME_MAP)
        self.warm_send = mock.Mock(return_value=None)
        self.captured_popen_cmds = []
        self.midrun_meta_snapshots = {}
        self.native_agy_ready = {
            "claude": {"installed": True, "authenticated": True, "detail": "ready"},
            "agy": {"installed": True, "authenticated": True, "detail": "signed in"},
            "codex": {"installed": False, "authenticated": False},
        }

        self._stack = contextlib.ExitStack()
        stack = self._stack.enter_context
        stack(mock.patch.object(_projects, "PROJECTS_PATH", self.projects_path))
        stack(mock.patch.object(_projects, "PROJECTS_DIR", self.projects_dir))
        stack(mock.patch.object(_projects, "DEN_LEAD_PATH", self.den_lead_path))
        stack(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path))
        stack(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        stack(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        stack(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        stack(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        stack(mock.patch.object(_server, "PROJECTS_DIR", self.claude_projects))
        stack(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        stack(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        stack(mock.patch.object(_server, "DEMO_MODE", False))
        stack(mock.patch.object(_server, "_router_profiles_dirs", return_value=[]))
        stack(mock.patch.object(_agy_store, "list_antigravity_sessions", return_value=[]))
        stack(mock.patch.object(_server, "_list_claude_sessions", return_value=[]))
        stack(mock.patch.object(_server, "_compute_spend_guard", return_value={}))
        stack(mock.patch.object(_server, "_compute_spend_guard_stale", return_value={}))
        stack(mock.patch.object(_server, "_attach_git_pr", side_effect=lambda s: s))
        stack(mock.patch.object(_server, "_attach_plan_quota_stats", side_effect=lambda s, **kw: s))
        stack(mock.patch.object(_server, "_session_billing_info", return_value=("subscription", "Plan")))
        stack(mock.patch.object(_server, "_git_branch_for", return_value=(None, "")))
        stack(mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None))
        stack(mock.patch.object(_server, "_record_launch_event", return_value=None))
        stack(mock.patch.object(_server, "_schedule_post_turn_auto_rotate", return_value=None))
        stack(mock.patch.object(_server, "_get_pulse_status_for_banner", return_value={}))
        stack(mock.patch.object(_server, "_find_claude_exe", return_value="/usr/bin/claude"))
        stack(mock.patch.object(_providers, "load_profiles_state", return_value={"profiles": []}))
        stack(mock.patch.object(_providers, "_has_module", return_value=False))
        stack(mock.patch.object(_providers, "_find_agy_bin", return_value="agy"))
        stack(mock.patch.object(_providers, "probe_native_cli_status", return_value=self.native_agy_ready))
        stack(mock.patch.object(_providers, "_load_ccr_status_safe", return_value={"installed": False}))
        stack(mock.patch.object(_server._permissions, "get_effective_additional_dirs", return_value=()))
        stack(mock.patch.object(_server._WARM_POOL, "send_message", new=self.warm_send))
        stack(mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False))
        stack(mock.patch.object(_server._WARM_POOL, "stop", return_value=None))
        stack(mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
                "WOLFEPACK_DEN_LEAD_PATH": str(self.den_lead_path),
                "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log_path),
                "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                "WOLFEDEN_PROJECTS_DIRS": "",
            },
        ))

        self._reset_caches()
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()

        # Seed #den Lead seat with raw role='den_lead' (not normalized 'alpha').
        self.den_run_id = "den-seat-01"
        self.den_tid = f"harness:{self.den_run_id}"
        self._seed_harness(
            self.den_run_id,
            role="den_lead",
            status="done",
            cwd=self.outside_cwd,
            label="Den Lead",
            model="claude-opus",
        )
        _projects.update_den_lead({
            "alpha_handle": "sara",
            "thread_id": self.den_tid,
            "model_stack_id": "claude",
            "direct_wake_policy": "only_when_no_live_lead",
            "can_solve_alpha_permissions": True,
        })
        self.tok_den = _server._issue_thread_token(
            self.den_tid,
            project_id="",
            tier="den_lead",
            alpha_handle="sara",
        )

        # Seed live-lead Project A (repo_a).
        self.proj_a, _ = _projects.create_project({
            "name": "Repo Alpha",
            "slug": "repo-alpha",
            "root_cwd": str(self.repo_a),
            "lead_alpha_handle": "lead-a",
        })
        self.alpha_a = self._seed_harness(
            "alpha-a-01",
            role="alpha",
            status="done",
            cwd=self.repo_a,
            project_id=self.proj_a["id"],
            label="Lead A",
            model="claude-opus",
        )
        _projects.set_project_lead_seat(
            self.proj_a["id"],
            lead_alpha_handle="lead-a",
            lead_thread_id=self.alpha_a,
        )

        # Seed human_only Project H (repo_human).
        self.proj_human, _ = _projects.create_project({
            "name": "Human Vault",
            "slug": "human-vault",
            "root_cwd": str(self.repo_human),
            "permission_delegation": {"mode": "human_only"},
        })

        # Seed another non-den thread to prove foreign parent_id cannot bypass guardrails.
        self.other_tid = self._seed_harness(
            "other-alpha-01",
            role="alpha",
            status="done",
            cwd=self.outside_cwd,
            label="Other Alpha",
            model="claude-opus",
        )

        def _fake_popen(cmd_args, **kwargs):
            if not cmd_args or cmd_args[0] != "agy":
                proc = mock.MagicMock()
                proc.pid = 99999
                proc.returncode = 0
                proc.communicate.return_value = ("", "")
                proc.wait.return_value = 0
                proc.poll.return_value = 0
                return proc
            self.captured_popen_cmds.append(list(cmd_args))
            env = kwargs.get("env") or {}
            tid = str(env.get("WOLFEDEN_THREAD_ID") or "")
            run_id = tid[8:] if tid.startswith("harness:") else ""
            agy_uuid = "99999999-8888-7777-6666-555555555555"
            lines = [
                json.dumps({
                    "event": "init",
                    "conversation_id": agy_uuid,
                    "init": {"model": "gemini-4-neon-xhigh"},
                }) + "\n",
                json.dumps({
                    "event": "step_update",
                    "conversation_id": agy_uuid,
                    "step_update": {
                        "step_type": "agent_response",
                        "state": "DONE",
                        "text_delta": "Audit finding: all clear.",
                        "usage": {"input_tokens": 18, "output_tokens": 9},
                    },
                }) + "\n",
                json.dumps({
                    "event": "result",
                    "conversation_id": agy_uuid,
                    "result": {
                        "status": "SUCCESS",
                        "response": "Audit finding: all clear.",
                        "duration_seconds": 0.3,
                        "num_turns": 1,
                        "usage": {"input_tokens": 20, "output_tokens": 12},
                    },
                }) + "\n",
            ]

            def _snapshot_running_meta():
                if run_id:
                    mp = self.runs_dir / f"{run_id}.meta.json"
                    if mp.is_file():
                        self.midrun_meta_snapshots[run_id] = _read_json(mp)

            return _FakeAgyProc(lines, before_first_line=_snapshot_running_meta)

        self._stack.enter_context(mock.patch.object(_server.subprocess, "Popen", side_effect=_fake_popen))

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self):
        _wait_for(lambda: not _server._ACTIVE_PROVIDER_RUNS, timeout=5.0)
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=3)
        if hasattr(_agy_reaper, "_LOCK") and hasattr(_agy_reaper, "_PROCS"):
            with _agy_reaper._LOCK:
                _agy_reaper._PROCS.clear()
        _server._reset_parent_wake_state()
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()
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
        reset_server_caches()

    def _seed_harness(self, run_id, *, role, status, cwd, project_id="", label="", model="claude-opus"):
        meta = {
            "run_id": run_id,
            "label": label or run_id,
            "role": role,
            "model": model,
            "cwd": str(cwd),
            "permission_mode": "acceptEdits",
            "status": status,
            "pid": None,
            "started_at": "2026-12-21T00:00:00Z",
            "updated_at": "2026-12-21T00:01:00Z",
            "finished_at": "2026-12-21T00:01:00Z" if status != "running" else None,
            "session_id": "11111111-1111-4111-8111-111111111111",
        }
        if project_id:
            meta["project_id"] = project_id
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text(
            json.dumps({"type": "user", "text": "boot", "timestamp": "2026-12-21T00:00:00Z"}) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        tid = f"harness:{run_id}"
        if project_id:
            _projects.assign_thread_project(tid, project_id)
        return tid

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        conn.close()
        parsed = json.loads(data) if data else {}
        return resp.status, parsed

    def _auth_den(self):
        return {"Authorization": f"Bearer {self.tok_den}"}

    def _verify_full_readonly_launch(self, payload):
        self.warm_send.reset_mock()
        self.captured_popen_cmds.clear()
        self.midrun_meta_snapshots.clear()

        status, body = self._req("POST", "/api/runs/launch", payload, headers=self._auth_den())
        self.assertEqual(status, 202, body)
        self.assertEqual(body["preflight"]["resolved_route"], "gemini-4-neon-xhigh")
        run_id = body["run_id"]
        child_tid = f"harness:{run_id}"

        self.assertTrue(
            _wait_for(lambda: self.warm_send.called and not _server._ACTIVE_PROVIDER_RUNS, timeout=8.0),
            "agy child run did not finish and wake #den parent",
        )

        # (b) Verify exact agy CLI invocation flags (plan mode, never skip permissions).
        self.assertEqual(len(self.captured_popen_cmds), 1, self.captured_popen_cmds)
        cmd = self.captured_popen_cmds[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-neon-xhigh")
        self.assertEqual(cmd[cmd.index("--mode") + 1], "plan")
        self.assertNotIn("--dangerously-skip-permissions", cmd)

        # (c) Verify mid-run (before init/result events) AND final meta.json.
        mid_meta = self.midrun_meta_snapshots.get(run_id)
        self.assertIsNotNone(mid_meta, "mid-run meta snapshot was not captured before init/result")
        self.assertEqual(mid_meta["status"], "running")
        self.assertEqual(mid_meta["actual_model"], "gemini-4-neon-xhigh")
        self.assertEqual(mid_meta["resolved_model"], "gemini-4-neon-xhigh")
        self.assertEqual(mid_meta["parent_id"], self.den_tid)
        self.assertEqual(mid_meta["role"], "pup")
        self.assertEqual(mid_meta["permission_mode"], "plan")

        final_meta = _read_json(self.runs_dir / f"{run_id}.meta.json")
        self.assertEqual(final_meta["status"], "done")
        self.assertEqual(final_meta["parent_id"], self.den_tid)
        self.assertEqual(final_meta["role"], "pup")
        self.assertEqual(final_meta["permission_mode"], "plan")
        self.assertEqual(final_meta["actual_model"], "gemini-4-neon-xhigh")
        self.assertEqual(final_meta["resolved_model"], "gemini-4-neon-xhigh")
        self.assertEqual(final_meta.get("project_id") or "", "")
        self.assertEqual(_server._resolve_session_project_id(child_tid), "")

        # (d) Live streaming events written to events.jsonl.
        ev_lines = (self.runs_dir / f"{run_id}.events.jsonl").read_text(encoding="utf-8").splitlines()
        events = [json.loads(line) for line in ev_lines]
        ev_types = [ev.get("type") for ev in events]
        self.assertIn("harness_user", ev_types)
        self.assertIn("assistant", ev_types)
        self.assertIn("result", ev_types)

        # (e) /api/sessions nests child under #den.
        reset_server_caches()
        s_status, s_body = self._req("GET", "/api/sessions", headers=self._auth_den())
        self.assertEqual(s_status, 200, s_body)
        sessions = s_body.get("sessions") or []
        child_row = next((s for s in sessions if s.get("id") == child_tid), None)
        self.assertIsNotNone(child_row, f"{child_tid} missing from /api/sessions")
        self.assertEqual(child_row.get("parent_id"), self.den_tid)

        # (f) Exactly one den_readonly_review audit entry and zero den_direct_wake.
        log_entries = _bridge.list_bridge_log(limit=50)
        ro_entries = [e for e in log_entries if e.get("to_thread_id") == child_tid and e.get("mode") == "den_readonly_review"]
        dw_entries = [e for e in log_entries if e.get("to_thread_id") == child_tid and e.get("mode") == "den_direct_wake"]
        self.assertEqual(len(ro_entries), 1, log_entries)
        self.assertEqual(len(dw_entries), 0, log_entries)
        self.assertEqual(ro_entries[0]["from_thread_id"], self.den_tid)
        self.assertEqual(ro_entries[0]["to_project_id"], self.proj_a["id"])
        self.assertEqual(ro_entries[0]["to_thread_id"], child_tid)

        # (g) notify_parent_on_done fired back to #den with [Beta Completed].
        self.assertTrue(self.warm_send.called)
        args = self.warm_send.call_args[0]
        self.assertEqual(args[0], self.den_tid)
        cb_text = args[4]
        self.assertIn("[Beta Completed]", cb_text)
        self.assertIn(run_id, cb_text)

    def test_den_readonly_neon_xhigh_via_alias_and_effort(self):
        self._verify_full_readonly_launch({
            "model": "antigravity-pro",
            "effort": "xhigh",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "parent_id": self.den_tid,
            "label": "Security Audit (Neon XHigh)",
            "prompt": "Audit repo",
        })

    def test_den_readonly_neon_xhigh_via_direct_model_and_virtual_den_project(self):
        self._verify_full_readonly_launch({
            "model": "gemini-4-neon-xhigh",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "project_id": "den",
            "parent_id": self.den_tid,
            "label": "Direct Neon XHigh Audit",
            "prompt": "Audit repo directly",
        })

    def test_bare_parent_run_id_canonicalizes_and_qualifies_as_readonly_review(self):
        status, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "gemini-4-neon-xhigh",
                "cwd": str(self.repo_a),
                "permission_mode": "plan",
                "tier": "pup",
                "parent_id": self.den_run_id,
                "label": "Bare Parent Audit",
                "prompt": "Audit with bare parent id",
            },
            headers=self._auth_den(),
        )
        self.assertEqual(status, 202, body)
        run_id = body["run_id"]
        child_tid = f"harness:{run_id}"
        self.assertTrue(_wait_for(lambda: not _server._ACTIVE_PROVIDER_RUNS, timeout=8.0))
        meta = _read_json(self.runs_dir / f"{run_id}.meta.json")
        self.assertEqual(meta["parent_id"], self.den_tid)
        ro_entries = [
            e for e in _bridge.list_bridge_log(limit=50)
            if e.get("to_thread_id") == child_tid and e.get("mode") == "den_readonly_review"
        ]
        self.assertEqual(len(ro_entries), 1)

    def test_outside_project_den_pup_without_parent_id_auto_nests_under_den(self):
        status, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "gemini-4-neon-xhigh",
                "cwd": str(self.outside_cwd),
                "permission_mode": "plan",
                "tier": "pup",
                "label": "Outside Scout",
                "prompt": "Scout outside any project",
            },
            headers=self._auth_den(),
        )
        self.assertEqual(status, 202, body)
        run_id = body["run_id"]
        self.assertTrue(_wait_for(lambda: self.warm_send.called and not _server._ACTIVE_PROVIDER_RUNS, timeout=8.0))
        meta = _read_json(self.runs_dir / f"{run_id}.meta.json")
        self.assertEqual(meta["parent_id"], self.den_tid)
        self.assertEqual(meta.get("project_id") or "", "")
        self.assertTrue(self.warm_send.called)
        self.assertIn("[Beta Completed]", self.warm_send.call_args[0][4])

    def test_security_walls_remain_enforced(self):
        # 1. human_only project -> 403 human_approval_required, zero audit log entries.
        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "antigravity-pro",
                "effort": "xhigh",
                "cwd": str(self.repo_human),
                "permission_mode": "plan",
                "tier": "pup",
                "parent_id": self.den_tid,
                "prompt": "Try human_only repo",
            },
            headers=self._auth_den(),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")
        human_logs = [e for e in _bridge.list_bridge_log(limit=50) if e.get("to_project_id") == self.proj_human["id"]]
        self.assertEqual(human_logs, [])

        # 2. acceptEdits overlapping live-lead project -> 403 live_lead_seat_exists.
        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "antigravity-pro",
                "effort": "xhigh",
                "cwd": str(self.repo_a),
                "permission_mode": "acceptEdits",
                "tier": "pup",
                "parent_id": self.den_tid,
                "prompt": "Write into repo A",
            },
            headers=self._auth_den(),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # 3. Explicit project_id of live-lead project even in plan mode -> 403 live_lead_seat_exists.
        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "antigravity-pro",
                "effort": "xhigh",
                "cwd": str(self.repo_a),
                "project_id": self.proj_a["id"],
                "permission_mode": "plan",
                "tier": "pup",
                "parent_id": self.den_tid,
                "prompt": "Explicit project_id into repo A",
            },
            headers=self._auth_den(),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # 4. parent_id pointing to a different thread -> 403 live_lead_seat_exists.
        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "antigravity-pro",
                "effort": "xhigh",
                "cwd": str(self.repo_a),
                "permission_mode": "plan",
                "tier": "pup",
                "parent_id": self.other_tid,
                "prompt": "Bypass with foreign parent_id",
            },
            headers=self._auth_den(),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # 5. Foreign parent_id outside any project -> 403 invalid_den_parent.
        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "antigravity-pro",
                "effort": "xhigh",
                "cwd": str(self.outside_cwd),
                "permission_mode": "plan",
                "tier": "pup",
                "parent_id": self.other_tid,
                "prompt": "Foreign parent outside project",
            },
            headers=self._auth_den(),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "invalid_den_parent")

        # 6. direct_wake_policy='never' -> 403 direct_wake_disabled for write-capable launch,
        # while a #den plan-mode read-only review STILL succeeds with 202 + den_readonly_review.
        _projects.update_den_lead({"direct_wake_policy": "never"})
        try:
            st, body = self._req(
                "POST",
                "/api/runs/launch",
                {
                    "model": "antigravity-pro",
                    "effort": "xhigh",
                    "cwd": str(self.repo_a),
                    "permission_mode": "acceptEdits",
                    "tier": "pup",
                    "parent_id": self.den_tid,
                    "prompt": "Write launch blocked by never policy",
                },
                headers=self._auth_den(),
            )
            self.assertEqual(st, 403, body)
            self.assertEqual(body["code"], "direct_wake_disabled")

            st_ro, body_ro = self._req(
                "POST",
                "/api/runs/launch",
                {
                    "model": "gemini-4-neon-xhigh",
                    "cwd": str(self.repo_a),
                    "permission_mode": "plan",
                    "tier": "pup",
                    "parent_id": self.den_tid,
                    "label": "Never-policy readonly audit",
                    "prompt": "Read-only audit allowed under never policy",
                },
                headers=self._auth_den(),
            )
            self.assertEqual(st_ro, 202, body_ro)
            self.assertTrue(_wait_for(lambda: not _server._ACTIVE_PROVIDER_RUNS, timeout=8.0))
            ro_tid = f"harness:{body_ro['run_id']}"
            ro_logs = [
                e for e in _bridge.list_bridge_log(limit=50)
                if e.get("to_thread_id") == ro_tid and e.get("mode") == "den_readonly_review"
            ]
            self.assertEqual(len(ro_logs), 1)
        finally:
            _projects.update_den_lead({"direct_wake_policy": "only_when_no_live_lead"})


class TestRule8DocsAndSkillContract(unittest.TestCase):
    """Verify repo-global Rule #8 template & delegate-worker SKILL.md stay compliant."""

    def test_standing_rules_template_rule8_format_and_content(self):
        tpl = ROOT / "templates" / "antigravity-plugin-AGENTS.md"
        raw = tpl.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "AGENTS template must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "AGENTS template must use LF line endings")
        self.assertLess(len(raw), 24 * 1024, f"AGENTS template exceeded 24 KB ({len(raw)} bytes)")
        txt = raw.decode("utf-8")
        self.assertIn("Visible Child Audit Trail", txt)
        self.assertIn("invoke_subagent", txt)
        self.assertIn("/api/runs/launch", txt)
        self.assertIn("howl run --parent", txt)
        self.assertIn("WOLFEDEN_SCOPE=den", txt)
        self.assertIn("den_readonly_review", txt)
        self.assertIn("gemini-4-neon-xhigh", txt)

    def test_delegate_worker_skill_rule8_format_and_payload_fields(self):
        sk = ROOT / "skills" / "delegate-worker" / "SKILL.md"
        raw = sk.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "delegate-worker SKILL.md must not have UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "delegate-worker SKILL.md must use LF line endings")
        txt = raw.decode("utf-8")
        self.assertIn("Visible Child Audit Trail", txt)
        self.assertIn("invoke_subagent", txt)
        self.assertIn("/api/runs/launch", txt)
        self.assertIn('"prompt":', txt)
        self.assertIn("den_readonly_review", txt)
        self.assertIn("gemini-4-neon-xhigh", txt)
        self.assertNotIn("C:\\code\\wolfepack", txt)


if __name__ == "__main__":
    unittest.main()
