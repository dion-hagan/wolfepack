"""Hermetic + Playwright security tests for Gate 0.2 (wp-h9q.2):

1. H9 fix: bare unauthenticated localhost :4100 requests are NEVER treated as
   ``kind="human"`` / ``authenticated=True`` and are rejected with 401 on
   approvals, permission rules, global allowlists, run launches, and Tier-3
   human-only endpoints.
2. Per-process Human Session Token works via ``X-WolfeDen-Human-Token`` header
   and ``HttpOnly; SameSite=Strict`` cookie, is minted on browser HTML loads
   (never bare ``Accept: */*`` or agent-header requests), and passes Playwright
   browser smoke with zero console/401/403 errors.
3. Credential-less Python Pup sandbox scrubs host secrets and
   ``WOLFEDEN_HUMAN_TOKEN`` and isolates ``HOME``/``USERPROFILE``/``APPDATA``/
   ``XDG_CONFIG_HOME``/``GIT_CONFIG_GLOBAL`` into a per-run temp directory
   cleaned up after exit.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox, reset_server_caches  # noqa: E402

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
import fleet_planner as _fleet_planner  # noqa: E402
import janitor as _janitor  # noqa: E402
import permissions as _permissions  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import server as _server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:  # pragma: no cover - optional env dependency
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


class _StubWarmWorker:
    def __init__(self, worker_id="w-h9-1"):
        self.worker_id = worker_id
        self.responses = []

    def is_alive(self):
        return True

    def send_control_response(self, request_id, allow, **kwargs):
        self.responses.append((request_id, allow, kwargs))

    def stop(self):
        pass


class _HermeticGate02ServerMixin:
    """Spin up an isolated WolfeDen HTTP server on 127.0.0.1:0 with full cleanup."""

    def _start_hermetic_server(self):
        self._stack = contextlib.ExitStack()
        self.addCleanup(self._stack.close)

        tmp = tempfile.TemporaryDirectory(prefix="wolfeden-h9-test-")
        self._stack.callback(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)

        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.den_lead_path = self.tmp / "den-lead.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.config_path = self.tmp / "wolfeden.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.fleet_policy_path = self.tmp / "fleet-policy.json"
        self.fleet_audit_path = self.tmp / "fleet-audit.jsonl"
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.tmp / "repo-alpha"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / ".git").mkdir()

        self.config_path.write_text(
            json.dumps(
                {
                    "default_cwd": str(self.repo_dir),
                    "warm_sessions_enabled": False,
                    "auto_archive_pups": False,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        self.alphas_path.write_text(
            json.dumps(
                {
                    "alphas": [
                        {"handle": "sara", "name": "Sara", "model": "claude-opus", "pack_id": "claude"},
                        {"handle": "wolfe", "name": "Wolfe", "model": "claude-opus", "pack_id": "claude"},
                    ]
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        self.approvals = _server._ApprovalRegistry()
        self.pool = _server._WarmSessionPool()
        self._stack.callback(self.pool.shutdown_all)

        for target, attr, val in (
            (_projects, "PROJECTS_PATH", self.projects_path),
            (_projects, "PROJECTS_DIR", self.projects_dir),
            (_projects, "DEN_LEAD_PATH", self.den_lead_path),
            (_bridge, "BRIDGE_LOG_PATH", self.bridge_log_path),
            (_server, "RUNTIME_TOKENS_PATH", self.tokens_path),
            (_server, "WOLFEDEN_CONFIG_PATH", self.config_path),
            (_server, "RUNS_DIR", self.runs_dir),
            (_server, "EXTRA_RUNS_DIRS", []),
            (_server, "_APPROVALS", self.approvals),
            (_server, "_WARM_POOL", self.pool),
            (_server, "DEMO_MODE", False),
            (_council, "ALPHAS_PATH", self.alphas_path),
            (_providers, "PROFILES_PATH", self.profiles_path),
            (_server, "_FLEET_PLANNER_SERVICE", None),
            (_server, "_JANITOR_SERVICE", None),
            (_server, "_CRON_SCHEDULER", None),
        ):
            self._stack.enter_context(mock.patch.object(target, attr, val))

        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.projects_dir),
                    "WOLFEPACK_DEN_LEAD_PATH": str(self.den_lead_path),
                    "WOLFEPACK_BRIDGE_LOG_PATH": str(self.bridge_log_path),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                },
                clear=False,
            )
        )
        self._stack.enter_context(mock.patch.object(_server, "_list_claude_sessions", return_value=[]))
        self._stack.enter_context(mock.patch.object(_server._agy_store, "list_antigravity_sessions", return_value=[]))
        if hasattr(_beads_store, "BeadsCLI"):
            self._stack.enter_context(
                mock.patch.object(_beads_store.BeadsCLI, "list_beads", lambda *a, **kw: {"ok": True, "beads": []})
            )

        reset_server_caches()
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()
        self._stack.callback(_server._reset_runtime_tokens_cache)
        self._stack.callback(_bridge.reset_cooldown_cache)
        self._stack.callback(reset_server_caches)

        self.proj, _ = _projects.create_project({"name": "Alpha Project", "slug": "alpha", "root_cwd": str(self.repo_dir)})

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._server_thread.start()

        def _stop_httpd():
            self.httpd.shutdown()
            self.httpd.server_close()
            self._server_thread.join(timeout=3.0)

        self._stack.callback(_stop_httpd)

    def _raw_http(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        resp_headers = list(resp.getheaders())
        conn.close()
        try:
            parsed = json.loads(data) if data else {}
        except ValueError:
            parsed = {"_raw": data}
        return resp.status, parsed, resp_headers, data


class TestH9CallerResolutionAndTokenVerification(unittest.TestCase):
    def test_bare_headers_return_unauthenticated_never_human(self):
        for hdrs in ({}, None, {"Accept": "application/json"}):
            caller = _server._resolve_caller_from_headers(hdrs)
            self.assertEqual(caller["kind"], "unauthenticated")
            self.assertFalse(caller["authenticated"])
            self.assertNotEqual(caller["tier"], "human")
            self.assertIn(caller["tier"], ("", "unauthenticated"))

    def test_valid_human_header_and_cookie_authenticate_as_human(self):
        tok = _server.get_human_session_token()
        self.assertGreaterEqual(len(tok), 32)

        by_hdr = _server._resolve_caller_from_headers({_server.HUMAN_SESSION_HEADER: tok})
        self.assertEqual(by_hdr["kind"], "human")
        self.assertTrue(by_hdr["authenticated"])
        self.assertEqual(by_hdr["tier"], "human")

        cookie_hdr = _server.build_human_session_cookie_header(secure=False)
        self.assertIn(f"{_server.HUMAN_SESSION_COOKIE_NAME}=", cookie_hdr)
        self.assertIn("HttpOnly", cookie_hdr)
        self.assertIn("SameSite=Strict", cookie_hdr)
        self.assertIn("Path=/", cookie_hdr)
        self.assertNotIn("Secure", cookie_hdr)

        secure_cookie_hdr = _server.build_human_session_cookie_header(secure=True)
        self.assertIn("Secure", secure_cookie_hdr)

        cookie_pair = cookie_hdr.split(";", 1)[0]
        by_cookie = _server._resolve_caller_from_headers({"Cookie": cookie_pair})
        self.assertEqual(by_cookie["kind"], "human")
        self.assertTrue(by_cookie["authenticated"])
        self.assertEqual(by_cookie["tier"], "human")

    def test_invalid_human_token_or_cookie_fails_closed(self):
        bad_hdr = _server._resolve_caller_from_headers({_server.HUMAN_SESSION_HEADER: "wrong-token-value"})
        self.assertEqual(bad_hdr["kind"], "invalid_token")
        self.assertFalse(bad_hdr["authenticated"])

        bad_cookie = _server._resolve_caller_from_headers({"Cookie": f"{_server.HUMAN_SESSION_COOKIE_NAME}=deadbeef"})
        self.assertEqual(bad_cookie["kind"], "unauthenticated")
        self.assertFalse(bad_cookie["authenticated"])

        non_ascii_hdr = _server._resolve_caller_from_headers({_server.HUMAN_SESSION_HEADER: "tok\u2603nonascii"})
        self.assertEqual(non_ascii_hdr["kind"], "invalid_token")
        self.assertFalse(non_ascii_hdr["authenticated"])

        non_ascii_bearer = _server._resolve_caller_from_headers({"Authorization": "Bearer tok\u2603nonascii"})
        self.assertEqual(non_ascii_bearer["kind"], "invalid_token")
        self.assertFalse(non_ascii_bearer["authenticated"])

    def test_agent_headers_never_upgrade_to_human_even_with_valid_human_token(self):
        tok = _server.get_human_session_token()
        cookie_pair = _server.build_human_session_cookie_header().split(";", 1)[0]

        for extra in (
            {"X-WolfeDen-Role": "pup"},
            {"X-WolfeDen-Actor": "sara"},
            {"X-WolfeDen-Scope": "den"},
            {"X-WolfeDen-Thread-Id": "harness:pup-spoof"},
            {"Authorization": "Bearer unknown-agent-token"},
        ):
            hdrs_a = {_server.HUMAN_SESSION_HEADER: tok, **extra}
            hdrs_b = {"Cookie": cookie_pair, **extra}
            self.assertNotEqual(_server._resolve_caller_from_headers(hdrs_a)["kind"], "human", extra)
            self.assertNotEqual(_server._resolve_caller_from_headers(hdrs_b)["kind"], "human", extra)

    def test_permissions_can_agent_approve_fails_closed_for_unauthenticated(self):
        proj = {"id": "proj_test", "permission_delegation": {"mode": "beta_delegated"}}
        ok, code, _ = _permissions.can_agent_approve_project_request(
            proj,
            {"kind": "unauthenticated", "authenticated": False, "tier": "unauthenticated"},
            {"permission_tier": 2, "human_only": False},
        )
        self.assertFalse(ok)
        self.assertEqual(code, "human_auth_required")

        ok2, code2, _ = _permissions.can_agent_approve_project_request(
            proj,
            {"kind": "agent", "authenticated": False, "tier": "alpha", "project_id": "proj_test"},
            {"permission_tier": 2, "human_only": False},
        )
        self.assertFalse(ok2)
        self.assertEqual(code2, "human_auth_required")


class TestH9ProtectedEndpointsHttp(_HermeticGate02ServerMixin, unittest.TestCase):
    def setUp(self):
        self._start_hermetic_server()
        self.session_key = "harness:run-h9-target"
        self.enc_sid = urllib.parse.quote(self.session_key, safe="")
        self.req_id = "req-h9-1"
        self.stub_worker = _StubWarmWorker(worker_id="w-h9-1")
        with self.pool._lock:
            self.pool._workers[self.session_key] = self.stub_worker
        _projects.assign_thread_project(self.session_key, self.proj["id"])
        self.approvals.add(
            self.session_key,
            self.req_id,
            {
                "request_id": self.req_id,
                "session_key": self.session_key,
                "permission_tier": 2,
                "human_only": False,
                "protected_blocked": False,
                "is_safety_check": False,
                "tool_name": "Bash",
                "target_summary": "git status",
                "project_id": self.proj["id"],
            },
            {"_raw_input": {"command": "git status"}, "_worker_id": "w-h9-1", "_project_id": self.proj["id"]},
        )

        # Bind a Den Lead thread & issue an authenticated Den Lead Bearer token.
        self.den_tid = "harness:den-lead-1"
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": self.den_tid})
        self.den_tok = _server._issue_thread_token(self.den_tid, tier="den_lead", alpha_handle="sara")

        # Seed an Alpha thread (for spoofed X-WolfeDen-Thread-Id test).
        self.alpha_tid = "harness:alpha-1"
        _projects.assign_thread_project(self.alpha_tid, self.proj["id"])

    def test_bare_localhost_rejected_with_401_on_privileged_endpoints(self):
        pid = self.proj["id"]
        cases = [
            ("POST", f"/api/sessions/{self.enc_sid}/approvals/{self.req_id}", {"decision": "allow_once"}),
            ("GET", "/api/approvals", None),
            ("GET", f"/api/projects/{pid}/approvals", None),
            ("POST", f"/api/projects/{pid}/permissions/rules", {"rule": "Bash(git status)"}),
            ("DELETE", f"/api/projects/{pid}/permissions/rules/rule-missing", None),
            ("POST", "/api/permissions/allow", {"rule": "Bash(echo hi)"}),
            ("POST", "/api/permissions/remove", {"rule": "Bash(echo hi)"}),
            ("DELETE", "/api/permissions/allow", {"rule": "Bash(echo hi)"}),
            ("POST", "/api/runs/launch", {"model": "deepseek", "cwd": str(self.repo_dir), "prompt": "hi"}),
            ("POST", "/api/fleet/apply", {"dry_run": True}),
            ("PATCH", "/api/fleet/policy", {"max_total_active_agents": 8}),
            ("PATCH", "/api/den-lead", {"alpha_handle": "wolfe"}),
            ("POST", "/api/den-lead/launch", {}),
            ("POST", "/api/schedules", {"name": "evil", "cron": "*/5 * * * *", "prompt": "hi"}),
            ("PATCH", "/api/schedules/sched-1", {"enabled": True}),
            ("DELETE", "/api/schedules/sched-1", None),
            ("POST", "/api/schedules/sched-1/run", {}),
            ("PATCH", "/api/janitor/config", {"enabled": True}),
            ("POST", f"/api/projects/{pid}/seat/launch", {}),
            ("POST", f"/api/sessions/{self.enc_sid}/handoff", {}),
            ("POST", f"/api/sessions/{self.enc_sid}/reply", {"message": "hello"}),
            ("POST", f"/api/sessions/{self.enc_sid}/compact", {}),
            ("POST", f"/api/sessions/{self.enc_sid}/stop", None),
            ("POST", f"/api/sessions/{self.enc_sid}/clear", {}),
            ("POST", f"/api/sessions/{self.enc_sid}/archive", {"archived": True}),
            ("POST", "/api/sessions/archive", {"ids": [self.session_key], "archived": True}),
            ("PATCH", f"/api/sessions/{self.enc_sid}", {"label": "hijack"}),
            ("POST", f"/api/sessions/{self.enc_sid}/pr", {"pr_number": 1}),
            ("POST", f"/api/sessions/{self.enc_sid}/checkpoints/cp1/restore", None),
            ("POST", "/api/pack/notify", {"scope": "alpha", "message": "spoof"}),
            ("POST", "/api/config", {"lan_hub_enabled": True}),
            ("PATCH", "/api/config", {"lan_hub_enabled": True}),
            ("POST", "/api/uploads", {"name": "a.png", "data": "AA=="}),
            ("PUT", f"/api/projects/{pid}/memory", {"content": "poison"}),
            ("POST", "/api/memory", {"kind": "rules", "content": "poison"}),
            ("POST", "/api/memory/sync", {}),
            ("POST", "/api/lan-hub/rotate-token", None),
            ("POST", "/api/update", None),
            ("POST", "/api/update/apply", None),
            ("POST", "/api/skills/proposals", {"name": "x", "description": "d", "content": "c"}),
            ("POST", "/api/skills/proposals/p1/approve", {}),
            ("POST", "/api/skills/proposals/p1/reject", {}),
            ("POST", "/api/tasks", {"title": "hijack"}),
            ("PATCH", "/api/tasks/task-1", {"status": "done"}),
            ("DELETE", "/api/tasks/task-1", None),
            ("POST", "/api/beads", {"title": "hijack"}),
            ("PATCH", "/api/beads/wp-1", {"status": "closed"}),
            ("DELETE", "/api/beads/wp-1/deps", None),
            ("POST", "/api/projects", {"name": "Rogue", "root_cwd": str(self.repo_dir)}),
            ("PATCH", f"/api/projects/{pid}", {"description": "hijack"}),
            ("DELETE", f"/api/projects/{pid}", None),
            ("DELETE", f"/api/sessions/{self.enc_sid}/pr", None),
            ("POST", "/api/preview", {"thread_id": self.session_key, "text": "spoof", "kind": "done"}),
            ("POST", f"/api/sessions/{self.enc_sid}/preview", {"text": "spoof"}),
            ("POST", f"/api/sessions/{self.enc_sid}/pin", {"pinned": True}),
            ("POST", "/api/profiles", {"id": "p", "name": "p"}),
            ("DELETE", "/api/profiles/p", None),
            ("POST", "/api/alphas", {"name": "rogue"}),
            ("DELETE", "/api/alphas/rogue", None),
            ("POST", "/api/councils", {"name": "rogue"}),
            ("POST", "/api/fleet/simulate", {"beta_count": 1}),
            ("POST", "/api/fleet/quote", {"work_size": "small"}),
            ("POST", "/api/inbox/outputs/mark-all-read", {}),
            ("POST", "/api/recall/reindex", {}),
            ("POST", "/api/nonexistent-future-mutation", {"x": 1}),
            ("PATCH", "/api/nonexistent-future-mutation", {"x": 1}),
            ("PUT", "/api/nonexistent-future-mutation", {"x": 1}),
            ("DELETE", "/api/nonexistent-future-mutation", None),
        ]
        for method, path, payload in cases:
            with self.subTest(method=method, path=path):
                st, body, _, _ = self._raw_http(method, path, body=payload)
                self.assertEqual(st, 401, f"{method} {path} returned {st}: {body}")
                self.assertEqual(body.get("code"), "human_auth_required")

        # The pending approval must remain untouched after the rejected bare POST.
        self.assertTrue(self.approvals.has_pending(self.session_key))
        self.assertEqual(self.stub_worker.responses, [])

        # Explicit documented exemption: POST /api/lan-hub/pair authenticates
        # via its own pairing token in the body (NOT human_auth_required).
        st_pair, body_pair, _, _ = self._raw_http("POST", "/api/lan-hub/pair", body={"token": "wrong-token"})
        self.assertEqual(st_pair, 401)
        self.assertEqual(body_pair.get("error"), "invalid_lan_token")

    def test_authenticated_pup_cannot_call_human_only_mutations(self):
        pup_tid = "harness:pup-restrict-1"
        pup_tok = _server._issue_thread_token(pup_tid, project_id=self.proj["id"], tier="pup")
        pup_hdr = {"Authorization": f"Bearer {pup_tok}"}
        for method, path, payload in (
            ("DELETE", "/api/permissions/allow", {"rule": "Bash(echo hi)"}),
            ("POST", "/api/lan-hub/rotate-token", None),
            ("POST", "/api/update", None),
            ("POST", "/api/update/apply", None),
            ("POST", "/api/skills/proposals/p1/approve", {}),
            ("POST", "/api/skills/proposals/p1/reject", {}),
            ("POST", "/api/config", {"lan_hub_enabled": True}),
            ("PATCH", "/api/config", {"lan_hub_enabled": True}),
            ("DELETE", "/api/alphas/wolfe", None),
            ("POST", "/api/alphas/wolfe/delete", {}),
            ("POST", "/api/ccr/sync", {"models": []}),
            ("POST", "/api/ccr/providers", {"name": "rogue"}),
            ("POST", "/api/profiles", {"id": "p", "name": "p"}),
            ("POST", "/api/profiles/active", {"profile_id": "p"}),
            ("POST", "/api/profiles/reorder", {"order": []}),
            ("POST", "/api/profiles/failover-policy", {"enabled": False}),
            ("POST", "/api/profiles/p/toggle", {"enabled": False}),
            ("POST", "/api/profiles/p/delete", {}),
            ("DELETE", "/api/profiles/p", None),
            ("POST", "/api/failover/trigger", {"reason": "spoof"}),
            ("POST", "/api/failover/return", {}),
        ):
            with self.subTest(method=method, path=path):
                st, body, _, _ = self._raw_http(method, path, body=payload, headers=pup_hdr)
                self.assertEqual(st, 403, f"pup {method} {path} returned {st}: {body}")
                self.assertEqual(body.get("code"), "human_approval_required")

        for method, path, payload in (
            ("POST", "/api/alphas", {"name": "RoguePup"}),
            ("DELETE", "/api/tasks/task-1", None),
            ("POST", "/api/tasks/task-1/delete", {}),
        ):
            with self.subTest(pup_forbidden=method + " " + path):
                st, body, _, _ = self._raw_http(method, path, body=payload, headers=pup_hdr)
                self.assertEqual(st, 403, f"pup {method} {path} returned {st}: {body}")
                self.assertEqual(body.get("code"), "pup_forbidden")

    def test_spoofed_thread_id_without_bearer_rejected_with_401(self):
        pid = self.proj["id"]
        spoof = {"X-WolfeDen-Thread-Id": self.alpha_tid}
        for method, path, payload in (
            ("POST", f"/api/sessions/{self.enc_sid}/approvals/{self.req_id}", {"decision": "allow_once"}),
            ("POST", f"/api/projects/{pid}/permissions/rules", {"rule": "Bash(git status)"}),
            ("POST", "/api/runs/launch", {"model": "deepseek", "cwd": str(self.repo_dir), "prompt": "hi"}),
        ):
            with self.subTest(method=method, path=path):
                st, body, _, _ = self._raw_http(method, path, body=payload, headers=spoof)
                self.assertEqual(st, 401, f"spoofed {method} {path} returned {st}: {body}")

    def test_valid_human_token_header_and_cookie_succeed(self):
        pid = self.proj["id"]
        human_hdr = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        cookie_hdr = {"Cookie": _server.build_human_session_cookie_header().split(";", 1)[0]}

        st_get, body_get, _, _ = self._raw_http("GET", "/api/approvals", headers=human_hdr)
        self.assertEqual(st_get, 200, body_get)
        self.assertEqual(body_get.get("count"), 1)

        st_get_c, body_get_c, _, _ = self._raw_http("GET", "/api/approvals", headers=cookie_hdr)
        self.assertEqual(st_get_c, 200, body_get_c)
        self.assertEqual(body_get_c.get("count"), 1)

        st_add, body_add, _, _ = self._raw_http(
            "POST", f"/api/projects/{pid}/permissions/rules", {"rule": "Bash(git status)"}, headers=human_hdr
        )
        self.assertEqual(st_add, 201, body_add)
        rule_id = body_add["rule"]["id"]

        st_del, body_del, _, _ = self._raw_http(
            "DELETE", f"/api/projects/{pid}/permissions/rules/{rule_id}", headers=cookie_hdr
        )
        self.assertEqual(st_del, 200, body_del)

        st_dl, body_dl, _, _ = self._raw_http(
            "PATCH", "/api/den-lead", {"can_solve_alpha_permissions": True}, headers=human_hdr
        )
        self.assertEqual(st_dl, 200, body_dl)

        st_app, body_app, _, _ = self._raw_http(
            "POST",
            f"/api/sessions/{self.enc_sid}/approvals/{self.req_id}",
            {"decision": "allow_once"},
            headers=human_hdr,
        )
        self.assertEqual(st_app, 200, body_app)
        self.assertEqual(len(self.stub_worker.responses), 1)
        self.assertTrue(self.stub_worker.responses[0][1])

    def test_authenticated_den_lead_tier2_allowed_and_tier3_blocked(self):
        pid = self.proj["id"]
        dl_hdr = {"Authorization": f"Bearer {self.den_tok}"}

        st_get, body_get, _, _ = self._raw_http("GET", "/api/approvals", headers=dl_hdr)
        self.assertEqual(st_get, 200, body_get)

        st_rule, body_rule, _, _ = self._raw_http(
            "POST", f"/api/projects/{pid}/permissions/rules", {"rule": "Bash(pytest:*)"}, headers=dl_hdr
        )
        self.assertEqual(st_rule, 201, body_rule)

        for method, path, payload in (
            ("PATCH", "/api/den-lead", {"alpha_handle": "wolfe"}),
            ("POST", "/api/fleet/apply", {"dry_run": True}),
            ("PATCH", "/api/fleet/policy", {"max_total_active_agents": 8}),
            ("POST", "/api/permissions/allow", {"rule": "Bash(echo hi)"}),
        ):
            with self.subTest(method=method, path=path):
                st, body, _, _ = self._raw_http(method, path, body=payload, headers=dl_hdr)
                self.assertEqual(st, 403, f"Den Lead {method} {path} returned {st}: {body}")
                self.assertEqual(body.get("code"), "human_approval_required")

    def test_static_html_mints_human_token_only_for_browser_html_requests(self):
        tok = _server.get_human_session_token()
        browser_nav_hdrs = {
            "Accept": "text/html,application/xhtml+xml",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Site": "none",
        }

        # Real browser navigation receives meta tag + HttpOnly SameSite=Strict cookie + no-store.
        st, _, hdrs, raw = self._raw_http("GET", "/", headers=browser_nav_hdrs)
        self.assertEqual(st, 200)
        self.assertIn(f'<meta name="wolfeden-human-token" content="{tok}">', raw)
        hdr_map = {k.lower(): v for k, v in hdrs}
        self.assertIn(_server.HUMAN_SESSION_COOKIE_NAME + "=", hdr_map.get("set-cookie", ""))
        self.assertIn("HttpOnly", hdr_map.get("set-cookie", ""))
        self.assertIn("SameSite=Strict", hdr_map.get("set-cookie", ""))
        self.assertIn("no-store", hdr_map.get("cache-control", "").lower())

        # Bare curl (Accept: */*) AND curl -H 'Accept: text/html' (lacking Fetch Metadata) get NO token.
        for label, probe_hdrs in (
            ("bare_curl", {"Accept": "*/*"}),
            ("curl_accept_html", {"Accept": "text/html"}),
            ("cross_site_nav", {**browser_nav_hdrs, "Sec-Fetch-Site": "cross-site"}),
            ("non_nav_fetch", {**browser_nav_hdrs, "Sec-Fetch-Mode": "cors"}),
            ("dns_rebinding_host", {**browser_nav_hdrs, "Host": f"evil.example:{self.port}"}),
            ("agent_header", {**browser_nav_hdrs, "X-WolfeDen-Role": "pup"}),
        ):
            with self.subTest(case=label):
                st_p, _, hdrs_p, raw_p = self._raw_http("GET", "/", headers=probe_hdrs)
                self.assertEqual(st_p, 200)
                self.assertNotIn(tok, raw_p)
                self.assertNotIn('<meta name="wolfeden-human-token"', raw_p)
                self.assertNotIn(
                    _server.HUMAN_SESSION_COOKIE_NAME,
                    {k.lower(): v for k, v in hdrs_p}.get("set-cookie", ""),
                )

        # Opt-in strict pairing mode suppresses auto-mint even for real browser navigations.
        with mock.patch.dict(os.environ, {"WOLFEDEN_STRICT_HUMAN_PAIRING": "1"}, clear=False):
            st_s, _, hdrs_s, raw_s = self._raw_http("GET", "/", headers=browser_nav_hdrs)
            self.assertEqual(st_s, 200)
            self.assertNotIn(tok, raw_s)
            self.assertNotIn('<meta name="wolfeden-human-token"', raw_s)
            self.assertNotIn(
                _server.HUMAN_SESSION_COOKIE_NAME,
                {k.lower(): v for k, v in hdrs_s}.get("set-cookie", ""),
            )

        # Non-privileged reads remain open without auth.
        st_h, body_h, _, _ = self._raw_http("GET", "/api/health")
        self.assertEqual(st_h, 200)
        self.assertTrue(body_h.get("ok"))
        st_p, _, _, _ = self._raw_http("GET", "/api/projects")
        self.assertEqual(st_p, 200)

    def test_ngrok_trusted_host_and_oauth_redirect_mint_human_token(self):
        tok = _server.get_human_session_token()
        pid = self.proj["id"]
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg.update({"ngrok_enabled": True, "ngrok_domain": "wolfepack.ngrok.io"})
        self.config_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        base_nav = {
            "Accept": "text/html,application/xhtml+xml",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document",
        }

        # 1. Trusted configured ngrok host with Sec-Fetch-Site: none AND cross-site (OAuth redirect)
        #    over HTTPS mints meta token + Secure HttpOnly SameSite=Strict cookie.
        for label, host_val, site_val in (
            ("ngrok_none_nav", "wolfepack.ngrok.io", "none"),
            ("ngrok_same_origin_nav", "wolfepack.ngrok.io", "same-origin"),
            ("ngrok_oauth_cross_site_nav", "wolfepack.ngrok.io", "cross-site"),
            ("ngrok_case_and_port", "WolfePack.Ngrok.IO:443", "cross-site"),
        ):
            with self.subTest(case=label):
                hdrs_in = {
                    **base_nav,
                    "Host": host_val,
                    "Sec-Fetch-Site": site_val,
                    "X-Forwarded-Proto": "https",
                }
                st, _, resp_hdrs, raw = self._raw_http("GET", "/", headers=hdrs_in)
                self.assertEqual(st, 200)
                self.assertIn(f'<meta name="wolfeden-human-token" content="{tok}">', raw)
                hmap = {k.lower(): v for k, v in resp_hdrs}
                cookie_hdr = hmap.get("set-cookie", "")
                self.assertIn(_server.HUMAN_SESSION_COOKIE_NAME + "=", cookie_hdr)
                self.assertIn("HttpOnly", cookie_hdr)
                self.assertIn("SameSite=Strict", cookie_hdr)
                self.assertIn("Path=/", cookie_hdr)
                self.assertIn("Secure", cookie_hdr)
                self.assertIn("no-store", hmap.get("cache-control", "").lower())

        # Verify the minted meta token & cookie authorize /api/beads, /api/beads/views,
        # /api/cockpit/health, /api/approvals, and /api/projects/<id>/bridge/inbox.
        cookie_pair = _server.build_human_session_cookie_header(secure=True).split(";", 1)[0]
        with mock.patch.object(
            _beads_store.BeadsClient,
            "list_beads",
            lambda *a, **kw: {"ok": True, "beads": [], "count": 0, "beads_initialized": True},
        ):
            for auth_label, auth_hdrs in (
                ("meta_header", {_server.HUMAN_SESSION_HEADER: tok}),
                ("session_cookie", {"Cookie": cookie_pair}),
            ):
                for ep in (
                    f"/api/beads?project_id={pid}",
                    f"/api/beads/views?project_id={pid}",
                    f"/api/cockpit/health?project_id={pid}",
                    "/api/approvals",
                    f"/api/projects/{pid}/bridge/inbox",
                ):
                    with self.subTest(auth=auth_label, endpoint=ep):
                        st_ep, body_ep, _, _ = self._raw_http(
                            "GET",
                            ep,
                            headers={"Host": "wolfepack.ngrok.io", "X-Forwarded-Proto": "https", **auth_hdrs},
                        )
                        self.assertEqual(st_ep, 200, f"{auth_label} {ep} -> {st_ep}: {body_ep}")

        # 2. Live active ephemeral ngrok URL (from _get_ngrok_status) is trusted;
        #    a stale _NGROK_STATUS global when WOLFEDEN_DISABLE_NGROK=1 is NOT trusted.
        ephemeral_hdrs = {
            **base_nav,
            "Host": "ephemeral-abc123.ngrok-free.app",
            "Sec-Fetch-Site": "cross-site",
            "X-Forwarded-Proto": "https",
        }
        with mock.patch.object(
            _server,
            "_get_ngrok_status",
            return_value={"state": "running", "url": "https://ephemeral-abc123.ngrok-free.app"},
        ):
            st_e, _, hdrs_e, raw_e = self._raw_http("GET", "/", headers=ephemeral_hdrs)
            self.assertEqual(st_e, 200)
            self.assertIn(f'<meta name="wolfeden-human-token" content="{tok}">', raw_e)
            self.assertIn("Secure", {k.lower(): v for k, v in hdrs_e}.get("set-cookie", ""))

        with mock.patch.dict(
            _server._NGROK_STATUS,
            {"state": "online", "url": "https://ephemeral-abc123.ngrok-free.app"},
            clear=False,
        ):
            st_stale, _, hdrs_stale, raw_stale = self._raw_http("GET", "/", headers=ephemeral_hdrs)
            self.assertEqual(st_stale, 200)
            self.assertNotIn(tok, raw_stale)
            self.assertNotIn(
                _server.HUMAN_SESSION_COOKIE_NAME,
                {k.lower(): v for k, v in hdrs_stale}.get("set-cookie", ""),
            )

        # 3. Unconfigured/attacker hosts, trailing-dot host, non-HTTPS cross-site,
        #    non-document fetches, loopback cross-site, and agent headers STILL get NO token/cookie.
        for label, probe_hdrs in (
            ("evil_host", {**base_nav, "Host": "evil.example", "Sec-Fetch-Site": "none", "X-Forwarded-Proto": "https"}),
            ("other_ngrok_host", {**base_nav, "Host": "other.ngrok.io", "Sec-Fetch-Site": "none", "X-Forwarded-Proto": "https"}),
            ("trailing_dot_host", {**base_nav, "Host": "wolfepack.ngrok.io.", "Sec-Fetch-Site": "none", "X-Forwarded-Proto": "https"}),
            ("subdomain_spoof", {**base_nav, "Host": "sub.wolfepack.ngrok.io", "Sec-Fetch-Site": "cross-site", "X-Forwarded-Proto": "https"}),
            ("suffix_spoof", {**base_nav, "Host": "wolfepack.ngrok.io.evil.example", "Sec-Fetch-Site": "cross-site", "X-Forwarded-Proto": "https"}),
            ("ngrok_cross_site_no_https", {**base_nav, "Host": "wolfepack.ngrok.io", "Sec-Fetch-Site": "cross-site"}),
            ("ngrok_cross_site_cors", {**base_nav, "Host": "wolfepack.ngrok.io", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors", "X-Forwarded-Proto": "https"}),
            ("ngrok_cross_site_iframe", {**base_nav, "Host": "wolfepack.ngrok.io", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "iframe", "X-Forwarded-Proto": "https"}),
            ("loopback_cross_site_even_with_xfp", {**base_nav, "Host": f"127.0.0.1:{self.port}", "Sec-Fetch-Site": "cross-site", "X-Forwarded-Proto": "https"}),
            ("ngrok_agent_role", {**base_nav, "Host": "wolfepack.ngrok.io", "Sec-Fetch-Site": "cross-site", "X-Forwarded-Proto": "https", "X-WolfeDen-Role": "pup"}),
            ("ngrok_agent_thread", {**base_nav, "Host": "wolfepack.ngrok.io", "Sec-Fetch-Site": "none", "X-Forwarded-Proto": "https", "X-WolfeDen-Thread-Id": "harness:pup-1"}),
            ("ngrok_agent_auth", {**base_nav, "Host": "wolfepack.ngrok.io", "Sec-Fetch-Site": "none", "X-Forwarded-Proto": "https", "Authorization": "Bearer any"}),
        ):
            with self.subTest(rejected=label):
                st_p, _, hdrs_p, raw_p = self._raw_http("GET", "/", headers=probe_hdrs)
                self.assertEqual(st_p, 200)
                self.assertNotIn(tok, raw_p)
                self.assertNotIn('<meta name="wolfeden-human-token"', raw_p)
                self.assertNotIn(
                    _server.HUMAN_SESSION_COOKIE_NAME,
                    {k.lower(): v for k, v in hdrs_p}.get("set-cookie", ""),
                )

        # 3b. Error/blocked ngrok status suppresses cross-site mint; non-dict status fails safely.
        valid_ngrok_hdrs = {
            **base_nav,
            "Host": "wolfepack.ngrok.io",
            "Sec-Fetch-Site": "cross-site",
            "X-Forwarded-Proto": "https",
        }
        with mock.patch.object(_server, "_get_ngrok_status", return_value={"state": "error", "url": None}):
            st_err, _, hdrs_err, raw_err = self._raw_http("GET", "/", headers=valid_ngrok_hdrs)
            self.assertEqual(st_err, 200)
            self.assertNotIn(tok, raw_err)
            self.assertNotIn(_server.HUMAN_SESSION_COOKIE_NAME, {k.lower(): v for k, v in hdrs_err}.get("set-cookie", ""))
        with mock.patch.object(_server, "_get_ngrok_status", return_value="not-a-dict"):
            st_nd, _, _, raw_nd = self._raw_http("GET", "/", headers=valid_ngrok_hdrs)
            self.assertEqual(st_nd, 200)
            self.assertIn(f'<meta name="wolfeden-human-token" content="{tok}">', raw_nd)

        # 3c. LAN-bound server (0.0.0.0) still blocks loopback DNS-rebinding Host: evil.example,
        #     while allowing loopback and trusted ngrok hosts.
        with mock.patch.object(_server.WolfeDenHandler, "_lan_hub_bound_host", return_value="0.0.0.0"):
            st_lan_evil, _, hdrs_lan_evil, raw_lan_evil = self._raw_http(
                "GET",
                "/",
                headers={**base_nav, "Host": "evil.example", "Sec-Fetch-Site": "none"},
            )
            self.assertEqual(st_lan_evil, 200)
            self.assertNotIn(tok, raw_lan_evil)
            self.assertNotIn(_server.HUMAN_SESSION_COOKIE_NAME, {k.lower(): v for k, v in hdrs_lan_evil}.get("set-cookie", ""))

            st_lan_ng, _, _, raw_lan_ng = self._raw_http("GET", "/", headers=valid_ngrok_hdrs)
            self.assertEqual(st_lan_ng, 200)
            self.assertIn(f'<meta name="wolfeden-human-token" content="{tok}">', raw_lan_ng)

        # 3d. Misconfigured ngrok_domain=localhost/127.0.0.1 NEVER unlocks loopback cross-site mint.
        for bad_domain in ("localhost", "127.0.0.1"):
            cfg_bad = dict(cfg)
            cfg_bad.update({"ngrok_enabled": True, "ngrok_domain": bad_domain})
            self.config_path.write_text(json.dumps(cfg_bad, indent=2) + "\n", encoding="utf-8")
            st_bd, _, hdrs_bd, raw_bd = self._raw_http(
                "GET",
                "/",
                headers={
                    **base_nav,
                    "Host": f"{bad_domain}:{self.port}",
                    "Sec-Fetch-Site": "cross-site",
                    "X-Forwarded-Proto": "https",
                },
            )
            self.assertEqual(st_bd, 200)
            self.assertNotIn(tok, raw_bd)
            self.assertNotIn(_server.HUMAN_SESSION_COOKIE_NAME, {k.lower(): v for k, v in hdrs_bd}.get("set-cookie", ""))
        self.config_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

        # 4. DEMO_MODE and WOLFEDEN_STRICT_HUMAN_PAIRING=1 still block minting over ngrok.
        with mock.patch.object(_server, "DEMO_MODE", True):
            st_d, _, hdrs_d, raw_d = self._raw_http("GET", "/", headers=valid_ngrok_hdrs)
            self.assertEqual(st_d, 200)
            self.assertNotIn(tok, raw_d)
            self.assertNotIn(_server.HUMAN_SESSION_COOKIE_NAME, {k.lower(): v for k, v in hdrs_d}.get("set-cookie", ""))

        with mock.patch.dict(os.environ, {"WOLFEDEN_STRICT_HUMAN_PAIRING": "1"}, clear=False):
            st_sp, _, hdrs_sp, raw_sp = self._raw_http("GET", "/", headers=valid_ngrok_hdrs)
            self.assertEqual(st_sp, 200)
            self.assertNotIn(tok, raw_sp)
            self.assertNotIn(_server.HUMAN_SESSION_COOKIE_NAME, {k.lower(): v for k, v in hdrs_sp}.get("set-cookie", ""))

        # 5. Disabling ngrok_enabled revokes trust for configured ngrok_domain immediately.
        cfg["ngrok_enabled"] = False
        self.config_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
        st_off, _, hdrs_off, raw_off = self._raw_http("GET", "/", headers=valid_ngrok_hdrs)
        self.assertEqual(st_off, 200)
        self.assertNotIn(tok, raw_off)
        self.assertNotIn('<meta name="wolfeden-human-token"', raw_off)
        self.assertNotIn(_server.HUMAN_SESSION_COOKIE_NAME, {k.lower(): v for k, v in hdrs_off}.get("set-cookie", ""))

    def test_unauthenticated_beads_and_views_return_401_not_403(self):
        pid = self.proj["id"]
        for path in (
            f"/api/beads?project_id={pid}",
            f"/api/beads/wp-1?project_id={pid}",
            "/api/beads/batch?ids=wp-1",
            f"/api/beads/views?project_id={pid}",
            f"/api/cockpit/health?project_id={pid}",
        ):
            with self.subTest(path=path):
                st, body, _, _ = self._raw_http("GET", path)
                self.assertEqual(st, 401, f"GET {path} returned {st}: {body}")
                self.assertEqual(body.get("code"), "human_auth_required")

        # Authenticated project-less (orphan) agent STILL gets 403 cross_project_denied.
        orphan_tok = _server._issue_thread_token("harness:orphan-agent-1", project_id="", tier="pup")
        orphan_hdr = {"Authorization": f"Bearer {orphan_tok}"}
        for path in (f"/api/beads?project_id={pid}", f"/api/beads/views?project_id={pid}"):
            with self.subTest(orphan=path):
                st_o, body_o, _, _ = self._raw_http("GET", path, headers=orphan_hdr)
                self.assertEqual(st_o, 403, f"orphan GET {path} returned {st_o}: {body_o}")
                self.assertEqual(body_o.get("code"), "cross_project_denied")


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestH9PlaywrightBrowserAuthSmoke(_HermeticGate02ServerMixin, unittest.TestCase):
    def setUp(self):
        self._start_hermetic_server()

    def test_browser_ui_loads_and_calls_protected_apis_without_401_or_console_errors(self):
        base = f"http://127.0.0.1:{self.port}"
        pid = self.proj["id"]
        console_errors = []
        page_errors = []
        auth_failures = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context()
                page = ctx.new_page()
                page.on(
                    "console",
                    lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                )
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.on(
                    "response",
                    lambda resp: auth_failures.append((resp.status, resp.url))
                    if resp.status in (401, 403)
                    else None,
                )

                page.goto(base + "/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(1200)

                meta_tok = page.evaluate(
                    "() => { const m = document.querySelector('meta[name=\"wolfeden-human-token\"]'); return m ? m.getAttribute('content') : ''; }"
                )
                self.assertEqual(meta_tok, _server.get_human_session_token())

                cookies = ctx.cookies()
                human_cookies = [c for c in cookies if c.get("name") == _server.HUMAN_SESSION_COOKIE_NAME]
                self.assertEqual(len(human_cookies), 1)
                self.assertTrue(human_cookies[0].get("httpOnly"))
                self.assertEqual(human_cookies[0].get("sameSite"), "Strict")

                # Execute protected GET + POST + PATCH calls from browser context;
                # the head fetch wrapper + HttpOnly cookie authenticate seamlessly.
                res = page.evaluate(
                    """async (pid) => {
                        const r1 = await fetch("/api/approvals");
                        const r2 = await fetch("/api/projects/" + encodeURIComponent(pid) + "/permissions/rules", {
                            method: "POST",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ rule: "Bash(git status)" }),
                        });
                        const r3 = await fetch("/api/den-lead", {
                            method: "PATCH",
                            headers: { "Content-Type": "application/json" },
                            body: JSON.stringify({ can_solve_alpha_permissions: true }),
                        });
                        return { s1: r1.status, s2: r2.status, s3: r3.status };
                    }""",
                    pid,
                )
                self.assertEqual(res, {"s1": 200, "s2": 201, "s3": 200})
                self.assertEqual(page_errors, [])
                self.assertEqual(console_errors, [])
                self.assertEqual(auth_failures, [])
            finally:
                browser.close()

    def test_stale_human_token_triggers_single_loop_guarded_reload(self):
        base = f"http://127.0.0.1:{self.port}"
        live_tok = _server.get_human_session_token()

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                ctx = browser.new_context()
                page = ctx.new_page()
                page.goto(base + "/", wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(400)

                # Simulate an open tab left behind after a server restart / Pulse swap:
                # mutate the meta token to a stale value and trigger a protected /api/ call.
                with page.expect_navigation(wait_until="domcontentloaded", timeout=10000):
                    page.evaluate(
                        """() => {
                            const m = document.querySelector('meta[name="wolfeden-human-token"]');
                            if (m) m.setAttribute('content', 'stale-old-process-token');
                            fetch('/api/approvals').catch(() => {});
                        }"""
                    )
                page.wait_for_timeout(300)

                # After auto-reload, page has the live server token and guard timestamp set.
                recovered = page.evaluate(
                    """() => {
                        const m = document.querySelector('meta[name="wolfeden-human-token"]');
                        return {
                            tok: m ? m.getAttribute('content') : '',
                            guard: window.sessionStorage.getItem('wolfeden_human_token_reload_ts') || '',
                        };
                    }"""
                )
                self.assertEqual(recovered["tok"], live_tok)
                self.assertTrue(recovered["guard"].isdigit())

                # Loop guard: another stale-token 401 within 30s must NOT reload again.
                reloads = []
                page.on("framenavigated", lambda frame: reloads.append(frame.url) if frame == page.main_frame else None)
                status_after = page.evaluate(
                    """async () => {
                        const m = document.querySelector('meta[name="wolfeden-human-token"]');
                        if (m) m.setAttribute('content', 'stale-second-attempt');
                        const r = await fetch('/api/approvals');
                        return r.status;
                    }"""
                )
                page.wait_for_timeout(500)
                self.assertEqual(status_after, 401)
                self.assertEqual(reloads, [], f"Loop guard failed; unexpected reloads: {reloads}")
            finally:
                browser.close()


class TestPythonPupCredentialLessSandbox(unittest.TestCase):
    def test_scrub_pup_env_removes_host_secrets_and_isolates_home(self):
        sb = _providers.create_pup_sandbox_home("run-unit-sb")
        try:
            poisoned = {
                "PATH": "/usr/bin",
                "WOLFEDEN_PROJECT_ID": "proj_1",
                "WOLFEDEN_TIER": "pup",
                "HOME": "/host/home",
                "USERPROFILE": r"C:\Users\host",
                "APPDATA": r"C:\Users\host\AppData\Roaming",
                "XDG_CONFIG_HOME": "/host/.config",
                "AWS_ACCESS_KEY_ID": "AKIA_FAKE",
                "aws_secret_access_key": "secret_aws",
                "GITHUB_TOKEN": "ghp_secret",
                "GH_TOKEN": "gho_secret",
                "DO_TOKEN": "dop_v1_secret",
                "DIGITALOCEAN_ACCESS_TOKEN": "dop_v1_other",
                "OPENAI_API_KEY": "sk-openai",
                "ANTHROPIC_API_KEY": "sk-ant",
                "ANTHROPIC_AUTH_TOKEN": "ant-tok",
                "OPENROUTER_API_KEY": "sk-or",
                "BUNNY_STORAGE_KEY": "bunny-key",
                "STRIPE_SECRET_KEY": "sk_live_fake",
                "DATABASE_URL": "postgres://user:pass@host/db",
                "SSH_AUTH_SOCK": "/tmp/ssh-agent.sock",
                "WOLFEDEN_HUMAN_TOKEN": "human-secret",
                "WOLFEDEN_HUMAN_SESSION_TOKEN": "human-sess-secret",
                "WOLFEDEN_LAN_TOKEN": "lan-secret",
            }
            before = dict(poisoned)
            cleaned = _providers.scrub_pup_env(poisoned, sandbox_home=sb)

            # Input must never be mutated.
            self.assertEqual(poisoned, before)

            # Safe vars survive.
            self.assertEqual(cleaned["PATH"], "/usr/bin")
            self.assertEqual(cleaned["WOLFEDEN_PROJECT_ID"], "proj_1")

            # Every sensitive var is gone.
            for forbidden in (
                "AWS_ACCESS_KEY_ID",
                "aws_secret_access_key",
                "GITHUB_TOKEN",
                "GH_TOKEN",
                "DO_TOKEN",
                "DIGITALOCEAN_ACCESS_TOKEN",
                "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_AUTH_TOKEN",
                "OPENROUTER_API_KEY",
                "BUNNY_STORAGE_KEY",
                "STRIPE_SECRET_KEY",
                "DATABASE_URL",
                "SSH_AUTH_SOCK",
                "WOLFEDEN_HUMAN_TOKEN",
                "WOLFEDEN_HUMAN_SESSION_TOKEN",
                "WOLFEDEN_LAN_TOKEN",
            ):
                self.assertNotIn(forbidden, cleaned)

            # Isolated sandbox home layout & env pointers.
            self.assertEqual(cleaned["HOME"], str(sb))
            self.assertEqual(cleaned["USERPROFILE"], str(sb))
            self.assertEqual(cleaned["APPDATA"], str(sb / "appdata"))
            self.assertEqual(cleaned["XDG_CONFIG_HOME"], str(sb / "xdg-config"))
            self.assertEqual(cleaned["GIT_CONFIG_GLOBAL"], str(sb / ".gitconfig"))
            self.assertEqual(cleaned["GIT_TERMINAL_PROMPT"], "0")
            self.assertTrue((sb / "appdata").is_dir())
            self.assertTrue((sb / "xdg-config").is_dir())
            self.assertTrue((sb / ".claude").is_dir())
            self.assertTrue((sb / ".gitconfig").is_file())
            self.assertFalse((sb / ".ssh").exists())
            self.assertFalse((sb / ".aws").exists())

            # Provider opt-in keeps Anthropic key ONLY, never human token or cloud creds.
            with_ant = _providers.scrub_pup_env(poisoned, sandbox_home=sb, allow_anthropic_auth=True)
            self.assertEqual(with_ant.get("ANTHROPIC_API_KEY"), "sk-ant")
            self.assertNotIn("WOLFEDEN_HUMAN_TOKEN", with_ant)
            self.assertNotIn("AWS_ACCESS_KEY_ID", with_ant)
            self.assertNotIn("GITHUB_TOKEN", with_ant)
            self.assertNotIn("OPENROUTER_API_KEY", with_ant)
        finally:
            _providers.cleanup_pup_sandbox_home(sb)
        self.assertFalse(sb.exists())

    def test_thread_env_strips_human_tokens_for_all_tiers_and_scrubs_pup_tier(self):
        poison = {
            "WOLFEDEN_HUMAN_TOKEN": "human-secret",
            "WOLFEDEN_HUMAN_SESSION_TOKEN": "human-sess",
            "WOLFEDEN_LAN_TOKEN": "lan-secret",
            "AWS_SECRET_ACCESS_KEY": "aws-secret",
            "GITHUB_TOKEN": "ghp_secret",
            "BUNNY_API_KEY": "bunny-secret",
            "DO_TOKEN": "do-secret",
        }
        with mock.patch.dict(os.environ, poison, clear=False):
            alpha_env = _server._thread_env("harness:alpha-env-1", tier="alpha")
            self.assertNotIn("WOLFEDEN_HUMAN_TOKEN", alpha_env)
            self.assertNotIn("WOLFEDEN_HUMAN_SESSION_TOKEN", alpha_env)
            self.assertNotIn("WOLFEDEN_LAN_TOKEN", alpha_env)

            pup_env = _server._thread_env("harness:pup-env-1", tier="pup")
            for k in poison:
                self.assertNotIn(k, pup_env)

            rev_env = _server._thread_env("harness:rev-env-1", tier="reviewer")
            for k in poison:
                self.assertNotIn(k, rev_env)

            # Empty tier on a harness thread fails closed into the Pup sandbox (Go parity).
            self.assertTrue(_providers.is_pup_sandbox_role(""))
            empty_harness_env = _server._thread_env("harness:untyped-1", tier="")
            for k in poison:
                self.assertNotIn(k, empty_harness_env)

            # Tool-config, git-config, and Windows home-pointer env vars are scrubbed/repointed too.
            sb = _providers.create_pup_sandbox_home("cfg-parity")
            try:
                extra_cfg = _providers.scrub_pup_env({
                    "KUBECONFIG": "/host/.kube/config",
                    "DOCKER_CONFIG": "/host/.docker",
                    "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "credential.helper",
                    "GIT_CONFIG_VALUE_0": "store",
                    "GIT_CONFIG_PARAMETERS": "'credential.helper=store'",
                    "NPM_CONFIG_TOKEN": "npm_sec",
                    "LOCALAPPDATA": r"C:\Users\host\AppData\Local",
                    "HOMEDRIVE": "Z:",
                    "HOMEPATH": r"\Users\host",
                    "PATH": "/usr/bin",
                }, sandbox_home=sb)
                for k in ("KUBECONFIG", "DOCKER_CONFIG", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0", "GIT_CONFIG_PARAMETERS", "NPM_CONFIG_TOKEN"):
                    self.assertNotIn(k, extra_cfg)
                self.assertEqual(extra_cfg.get("PATH"), "/usr/bin")
                self.assertEqual(extra_cfg.get("LOCALAPPDATA"), str(sb / "localappdata"))
                self.assertTrue((sb / "localappdata").is_dir())
                if sb.drive:
                    self.assertEqual(extra_cfg.get("HOMEDRIVE"), sb.drive)
                    self.assertEqual(extra_cfg.get("HOMEPATH"), str(sb)[len(sb.drive):])
                else:
                    self.assertNotIn("HOMEDRIVE", extra_cfg)
                    self.assertNotIn("HOMEPATH", extra_cfg)
            finally:
                _providers.cleanup_pup_sandbox_home(sb)

    def test_run_provider_prompt_pup_skips_in_process_antigravity_sdk(self):
        sdk_called = []
        cli_captured = {}

        def _fake_sdk(*args, **kwargs):
            sdk_called.append(True)
            return (True, "sdk-leaked", None)

        def _fake_run_subprocess(cmd, cwd, env, timeout, input_text=None):
            cli_captured["env"] = dict(env)
            res = mock.MagicMock()
            res.returncode = 0
            res.stdout = json.dumps({"status": "SUCCESS", "response": "ok-cli"})
            res.stderr = ""
            return res

        with tempfile.TemporaryDirectory() as cwd_tmp:
            with mock.patch.dict(os.environ, {"AWS_SECRET_ACCESS_KEY": "aws-sec", "WOLFEDEN_HUMAN_TOKEN": "h-sec"}, clear=False), \
                 mock.patch.object(_providers, "_try_antigravity_sdk", side_effect=_fake_sdk), \
                 mock.patch.object(_providers, "probe_native_cli_status", return_value={"agy": {"bin_path": "agy", "authenticated": True}}), \
                 mock.patch.object(_providers, "_run_subprocess", side_effect=_fake_run_subprocess):
                out = _providers.run_provider_prompt(
                    model="helium",
                    prompt="hello",
                    cwd=cwd_tmp,
                    extra_env={"WOLFEDEN_TIER": "pup"},
                )
        self.assertTrue(out.get("ok"), out)
        self.assertEqual(out.get("transport"), "agy_cli")
        self.assertEqual(sdk_called, [], "Sandboxed Pup must never run in-process _try_antigravity_sdk")
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", cli_captured["env"])
        self.assertNotIn("WOLFEDEN_HUMAN_TOKEN", cli_captured["env"])

    def test_set_preview_script_attaches_thread_bearer_token(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("set_preview_mod", str(ROOT / "scripts" / "set-preview.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        captured = {}

        class _FakeResp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self):
                return b'{"ok": true, "status_preview": "hi", "status_preview_kind": "working"}'

        class _FakeOpener:
            def open(self, req, timeout=5.0):
                captured["auth"] = req.get_header("Authorization")
                return _FakeResp()

        with mock.patch.dict(os.environ, {"WOLFEDEN_THREAD_TOKEN": "tok-abc-123"}, clear=False), \
             mock.patch("urllib.request.build_opener", return_value=_FakeOpener()):
            res = mod.post_preview("harness:t1", "hi", kind="working")
        self.assertTrue(res.get("ok"))
        self.assertEqual(captured.get("auth"), "Bearer tok-abc-123")

    def test_run_provider_prompt_pup_isolates_sandbox_home_and_cleans_up(self):
        captured = {}

        def _fake_run_subprocess(cmd, cwd, env, timeout, input_text=None):
            captured["env"] = dict(env)
            captured["home_exists_during_run"] = pathlib.Path(env["HOME"]).is_dir()
            res = mock.MagicMock()
            res.returncode = 0
            res.stdout = json.dumps({"type": "result", "result": "ok", "session_id": "11111111-1111-4111-8111-111111111111"})
            res.stderr = ""
            return res

        with tempfile.TemporaryDirectory() as cwd_tmp:
            poison = {
                "AWS_SECRET_ACCESS_KEY": "aws-sec",
                "GITHUB_TOKEN": "ghp_sec",
                "DO_TOKEN": "do-sec",
                "BUNNY_STORAGE_KEY": "bunny-sec",
                "WOLFEDEN_HUMAN_TOKEN": "human-sec",
                "OPENROUTER_API_KEY": "or-sec",
            }
            with mock.patch.dict(os.environ, poison, clear=False), \
                 mock.patch.object(_providers, "_find_claude_bin", return_value="claude"), \
                 mock.patch.object(_providers, "_run_subprocess", side_effect=_fake_run_subprocess):
                out = _providers.run_provider_prompt(
                    model="claude-sonnet",
                    prompt="hello",
                    cwd=cwd_tmp,
                    extra_env={"WOLFEDEN_TIER": "pup"},
                )
            self.assertTrue(out.get("ok"), out)
            env = captured["env"]
            for k in poison:
                self.assertNotIn(k, env)
            self.assertTrue(captured["home_exists_during_run"])
            sb_home = pathlib.Path(env["HOME"])
            self.assertTrue(
                sb_home.name.startswith(("wolfeden-pup-sandbox-", "wolfepack-pup-home-")),
                f"unexpected sandbox home dir name: {sb_home.name}",
            )
            self.assertEqual(env["USERPROFILE"], str(sb_home))
            self.assertEqual(env["APPDATA"], str(sb_home / "appdata"))
            self.assertEqual(env["XDG_CONFIG_HOME"], str(sb_home / "xdg-config"))
            self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")
            # Sandbox home must be removed after run_provider_prompt returns.
            self.assertFalse(sb_home.exists())

    def test_local_ccr_auth_token_and_api_key_helper_isolation(self):
        sb = _providers.create_pup_sandbox_home("ccr-py-unit")
        try:
            # Credential-less onboarding file exists inside SandboxHome.
            cj = sb / ".claude.json"
            self.assertTrue(cj.is_file())
            self.assertEqual(json.loads(cj.read_text(encoding="utf-8")), {"hasCompletedOnboarding": True})

            base = {
                "PATH": "/usr/bin",
                "ANTHROPIC_BASE_URL": "http://127.0.0.1:3456",
                "ANTHROPIC_AUTH_TOKEN": "ccr-profile-local-token",
                "ANTHROPIC_API_KEY": "sk-ant-real-host-key",
                "OPENROUTER_API_KEY": "sk-or-real-key",
                "GH_TOKEN": "ghp_real",
                "WOLFEDEN_HUMAN_TOKEN": "human-secret",
            }
            cleaned = _providers.scrub_pup_env(base, sandbox_home=sb, allow_local_ccr_auth_token=True)
            self.assertEqual(cleaned.get("ANTHROPIC_AUTH_TOKEN"), "ccr-profile-local-token")
            for forbidden in ("ANTHROPIC_API_KEY", "OPENROUTER_API_KEY", "GH_TOKEN", "WOLFEDEN_HUMAN_TOKEN"):
                self.assertNotIn(forbidden, cleaned)

            # Real sk-ant-* prefix is rejected even on loopback.
            real_tok = dict(base, ANTHROPIC_AUTH_TOKEN="sk-ant-oat01-secret")
            cleaned_real = _providers.scrub_pup_env(real_tok, sandbox_home=sb, allow_local_ccr_auth_token=True)
            self.assertNotIn("ANTHROPIC_AUTH_TOKEN", cleaned_real)

            # Non-loopback URL strips ANTHROPIC_AUTH_TOKEN.
            remote = dict(base, ANTHROPIC_BASE_URL="https://api.anthropic.com")
            cleaned_remote = _providers.scrub_pup_env(remote, sandbox_home=sb, allow_local_ccr_auth_token=True)
            self.assertNotIn("ANTHROPIC_AUTH_TOKEN", cleaned_remote)

            # CCR apiKeyHelper validation: accepts helper in CCR bin/, rejects shell metachars & traversal.
            with tempfile.TemporaryDirectory() as tmp:
                ccr_root = pathlib.Path(tmp) / "claude-code-router"
                bin_dir = ccr_root / "bin"
                bin_dir.mkdir(parents=True)
                wrapper = bin_dir / "ccr-claude-code-wrapper-claude-code.cmd"
                helper = bin_dir / "ccr-claude-code-api-key-claude-code.cmd"
                wrapper.write_text("@echo off\n", encoding="utf-8")
                helper.write_text("@echo off\necho tok\n", encoding="utf-8")
                self.assertEqual(_providers._resolve_ccr_api_key_helper(str(wrapper)), f'"{helper}"')
                self.assertIsNone(_providers._validate_ccr_api_key_helper(f"{helper} & whoami", bin_dir))
                outside = pathlib.Path(tmp) / "ccr-claude-code-api-key-claude-code.cmd"
                outside.write_text("evil\n", encoding="utf-8")
                self.assertIsNone(_providers._validate_ccr_api_key_helper(str(outside), bin_dir))
        finally:
            _providers.cleanup_pup_sandbox_home(sb)


if __name__ == "__main__":
    unittest.main()
