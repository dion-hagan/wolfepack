#!/usr/bin/env python3
"""Track 1 Milestone 2 test suite: Isolation Fences & 3-Tier Delegated Permissions.

Covers every M2 deliverable end-to-end (stdlib-only, 100% hermetic):
1. Caller Identity & Runtime Tokens (`_thread_env`, `runtime-tokens.json`, `_resolve_caller_from_headers`).
2. API & Pack Visibility Fence (`/api/sessions`, `/api/runs/launch`, `/api/sessions/<id>/reply`,
   `/api/projects/directory`, Beta council consult policy on `/api/council/ask` & `_trigger_alpha_mentions`,
   and hardened `/api/projects/<id>/stack-proposal`).
3. PreToolUse Filesystem Fence Hook (`hooks/project-fence-hook.py` in `write_fenced`, `strict`,
   `advisory` modes via real subprocess stdin/stdout/stderr), post-turn scanner, and
   `/api/projects/<id>/fence-events` + `/ack` + `fence_warning_count`.
4. Preset auto-detection on `create_project` & protected `permission_delegation` manifest rules.
5. Tier-1 0ms auto-approve in `_WarmWorker._handle_control_request` & project permissions CRUD/revoke API.
6. Tier-2 delegated live approvals (`beta_delegated`, `alpha_auto`, `human_only`, `allow_for_project`,
   `escalate_to_human`, Pup `403 pup_approval_denied`) & Tier-3 hard human-only guardrails.
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
HOOK_PATH = ROOT / "hooks" / "project-fence-hook.py"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import council as _council  # noqa: E402
import permissions as _permissions  # noqa: E402
import projects as _projects  # noqa: E402
import providers as _providers  # noqa: E402
import server as _server  # noqa: E402


def _write_json(path: pathlib.Path, data) -> pathlib.Path:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
    return path


def _read_json(path: pathlib.Path):
    return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))


class _HermeticM2Mixin:
    """Isolates all WolfeDen state inside a TemporaryDirectory and starts a live local HTTP server."""

    def _setup_hermetic(self, *, start_http=True):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"
        self.claude_settings_path = self.root / "claude-settings.json"
        self.councils_dir = self.root / "councils"
        self.councils_dir.mkdir(parents=True, exist_ok=True)

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(self.claude_settings_path, {"permissions": {"allow": [], "deny": [], "additionalDirectories": []}})

        self.repo_a = self.root / "repo_a"
        self.repo_a.mkdir(parents=True, exist_ok=True)
        (self.repo_a / ".git").mkdir()
        (self.repo_a / "requirements.txt").write_text("pytest\n", encoding="utf-8")
        self.wt_a = self.repo_a / ".claude" / "worktrees" / "wt1"
        self.wt_a.mkdir(parents=True, exist_ok=True)

        self.repo_b = self.root / "repo_b"
        self.repo_b.mkdir(parents=True, exist_ok=True)

        self.extra_ro = self.root / "shared_ro"
        self.extra_ro.mkdir(parents=True, exist_ok=True)
        self.extra_rw = self.root / "shared_rw"
        self.extra_rw.mkdir(parents=True, exist_ok=True)
        self.outside_dir = self.root / "outside_other_repo"
        self.outside_dir.mkdir(parents=True, exist_ok=True)

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        if hasattr(_council, "COUNCILS_PATH"):
            self._stack.enter_context(mock.patch.object(_council, "COUNCILS_PATH", self.councils_dir / "councils.json"))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_permissions, "CLAUDE_USER_SETTINGS_PATH", self.claude_settings_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(mock.patch.dict(os.environ, {"WOLFEPACK_PROJECTS_DIR": str(self.pdir), "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path)}))

        _server._reset_runtime_tokens_cache()
        self._orig_approvals = _server._APPROVALS
        _server._APPROVALS = _server._ApprovalRegistry()

        self._httpd = None
        self.base_url = ""
        if start_http:
            self._httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
            port = self._httpd.server_address[1]
            self.base_url = f"http://127.0.0.1:{port}"
            self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
            self._thread.start()

    def _teardown_hermetic(self):
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
        _server._APPROVALS = self._orig_approvals
        _server._reset_runtime_tokens_cache()
        self._stack.close()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None, *, headers=None):
        url = self.base_url + path
        if headers is None:
            # headers=None models a Human/CEO browser request; agents pass explicit headers.
            req_headers = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        else:
            req_headers = dict(headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw) if raw else {}

    def _seed_harness_session(self, run_id: str, *, cwd: pathlib.Path, role: str, project_id: str = "", label: str = ""):
        meta = {
            "run_id": run_id,
            "label": label or run_id,
            "role": role,
            "model": "deepseek",
            "resolved_model": "OpenRouter/deepseek/deepseek-v4.1-flash",
            "cwd": str(cwd),
            "permission_mode": "acceptEdits",
            "status": "done",
            "session_id": "11111111-1111-4111-8111-111111111111",
            "started_at": "2026-12-18T10:00:00Z",
            "updated_at": "2026-12-18T10:01:00Z",
        }
        if project_id:
            meta["project_id"] = project_id
        _write_json(self.runs_dir / f"{run_id}.meta.json", meta)
        (self.runs_dir / f"{run_id}.events.jsonl").write_text("", encoding="utf-8")
        tid = f"harness:{run_id}"
        if project_id:
            _projects.assign_thread_project(tid, project_id)
        return tid


# ---------------------------------------------------------------------------
# 1. Caller Identity & Runtime Tokens
# ---------------------------------------------------------------------------


class TestCallerTokensAndThreadEnv(_HermeticM2Mixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=False)
        self.proj_a, _ = _projects.create_project({"name": "AlphaProj", "root_cwd": str(self.repo_a)})

    def tearDown(self):
        self._teardown_hermetic()

    def test_thread_env_injects_project_id_and_persists_32byte_hex_token(self):
        tid = self._seed_harness_session("beta-1", cwd=self.repo_a, role="beta", project_id=self.proj_a["id"])
        env = _server._thread_env(tid, project_id=self.proj_a["id"], tier="beta")

        self.assertEqual(env["WOLFEDEN_THREAD_ID"], tid)
        self.assertEqual(env["WOLFEDEN_PROJECT_ID"], self.proj_a["id"])
        tok = env["WOLFEDEN_THREAD_TOKEN"]
        self.assertRegex(tok, r"^[0-9a-f]{64}$")
        self.assertTrue(self.tokens_path.is_file())

        # Survives server restart / in-memory cache reset.
        _server._reset_runtime_tokens_cache()
        rec = _server._lookup_thread_token(tok)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["thread_id"], tid)
        self.assertEqual(rec["tier"], "beta")
        self.assertEqual(rec["project_id"], self.proj_a["id"])

        # Re-calling _thread_env reuses the same token for the same thread.
        env2 = _server._thread_env(tid)
        self.assertEqual(env2["WOLFEDEN_THREAD_TOKEN"], tok)

    def test_caller_resolution_bearer_fallback_invalid_and_human(self):
        tid = self._seed_harness_session("alpha-1", cwd=self.repo_a, role="alpha", project_id=self.proj_a["id"])
        tok = _server._issue_thread_token(tid, project_id=self.proj_a["id"], tier="alpha", alpha_handle="sara")

        # Valid bearer token (also case-insensitive header name).
        caller = _server._resolve_caller_from_headers({"authorization": f"Bearer {tok}"})
        self.assertEqual(caller["kind"], "agent")
        self.assertTrue(caller["authenticated"])
        self.assertEqual(caller["thread_id"], tid)
        self.assertEqual(caller["tier"], "alpha")
        self.assertEqual(caller["project_id"], self.proj_a["id"])
        self.assertEqual(caller["alpha_handle"], "sara")

        # Unknown bearer token NEVER escalates to human.
        bad = _server._resolve_caller_from_headers({"Authorization": "Bearer deadbeef" * 4})
        self.assertEqual(bad["kind"], "invalid_token")
        self.assertFalse(bad["authenticated"])

        # X-WolfeDen-Thread-Id fallback resolves authoritative metadata.
        fb = _server._resolve_caller_from_headers({"X-WolfeDen-Thread-Id": tid})
        self.assertEqual(fb["kind"], "agent")
        self.assertFalse(fb["authenticated"])
        self.assertEqual(fb["tier"], "alpha")
        self.assertEqual(fb["project_id"], self.proj_a["id"])

        # Unknown thread id via X-WolfeDen-Thread-Id fails closed to pup.
        unknown_fb = _server._resolve_caller_from_headers({"X-WolfeDen-Thread-Id": "harness:ghost-999"})
        self.assertEqual(unknown_fb["kind"], "agent")
        self.assertEqual(unknown_fb["tier"], "pup")
        self.assertEqual(unknown_fb["project_id"], "")

        # H9: a bare request with no credential fails closed (no longer Human/CEO).
        anon = _server._resolve_caller_from_headers({})
        self.assertEqual(anon["kind"], "unauthenticated")
        self.assertFalse(anon["authenticated"])

        # Only a verified human session token resolves to Human/CEO.
        human = _server._resolve_caller_from_headers(
            {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        )
        self.assertEqual(human["kind"], "human")
        self.assertEqual(human["tier"], "human")
        self.assertTrue(human["authenticated"])


# ---------------------------------------------------------------------------
# 2. API & Pack Visibility Fence + Beta Council Consult Policy
# ---------------------------------------------------------------------------


class TestApiVisibilityAndCouncilFence(_HermeticM2Mixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=True)
        self.proj_a, _ = _projects.create_project({
            "name": "ProjectA",
            "root_cwd": str(self.repo_a),
            "extra_dirs": [
                {"path": str(self.extra_ro), "mode": "ro"},
                {"path": str(self.extra_rw), "mode": "rw"},
            ],
            "lead_alpha_handle": "sara",
        })
        self.proj_b, _ = _projects.create_project({
            "name": "ProjectB",
            "root_cwd": str(self.repo_b),
            "lead_alpha_handle": "wolfe",
        })
        self.alpha_a = self._seed_harness_session("alpha-a", cwd=self.repo_a, role="alpha", project_id=self.proj_a["id"])
        self.beta_a = self._seed_harness_session("beta-a", cwd=self.repo_a, role="beta", project_id=self.proj_a["id"])
        self.pup_a = self._seed_harness_session("pup-a", cwd=self.repo_a, role="pup", project_id=self.proj_a["id"])
        self.beta_b = self._seed_harness_session("beta-b", cwd=self.repo_b, role="beta", project_id=self.proj_b["id"])
        self.pup_b = self._seed_harness_session("pup-b", cwd=self.repo_b, role="pup", project_id=self.proj_b["id"])

        self.tok_alpha_a = _server._issue_thread_token(self.alpha_a, project_id=self.proj_a["id"], tier="alpha", alpha_handle="sara")
        self.tok_beta_a = _server._issue_thread_token(self.beta_a, project_id=self.proj_a["id"], tier="beta")
        self.tok_pup_a = _server._issue_thread_token(self.pup_a, project_id=self.proj_a["id"], tier="pup")
        self.tok_beta_b = _server._issue_thread_token(self.beta_b, project_id=self.proj_b["id"], tier="beta")

        # Keep _list_sessions strictly returning our seeded harness sessions.
        self._sessions_list = [
            {"id": self.alpha_a, "role": "alpha", "cwd": str(self.repo_a), "status": "done", "updated_at": "2026-12-18T10:01:00Z"},
            {"id": self.beta_a, "role": "beta", "cwd": str(self.repo_a), "status": "done", "updated_at": "2026-12-18T10:01:00Z"},
            {"id": self.pup_a, "role": "pup", "cwd": str(self.repo_a), "status": "done", "updated_at": "2026-12-18T10:01:00Z"},
            {"id": self.beta_b, "role": "beta", "cwd": str(self.repo_b), "status": "done", "updated_at": "2026-12-18T10:01:00Z"},
            {"id": self.pup_b, "role": "pup", "cwd": str(self.repo_b), "status": "done", "updated_at": "2026-12-18T10:01:00Z"},
        ]
        self._stack.enter_context(mock.patch.object(_server, "_list_sessions", side_effect=lambda: list(self._sessions_list)))

    def tearDown(self):
        self._teardown_hermetic()

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_get_sessions_strictly_scoped_by_role_and_project(self):
        # Invalid token -> 401.
        st, body = self._req("GET", "/api/sessions", headers=self._auth("bad-token"))
        self.assertEqual(st, 401)
        self.assertEqual(body["code"], "invalid_thread_token")

        # Beta A and Pup A see ONLY Project A sessions.
        for tok in (self.tok_beta_a, self.tok_pup_a, self.tok_alpha_a):
            st, body = self._req("GET", "/api/sessions", headers=self._auth(tok))
            self.assertEqual(st, 200)
            ids = {s["id"] for s in body["sessions"]}
            self.assertEqual(ids, {self.alpha_a, self.beta_a, self.pup_a})

        # Human sees all sessions, and can filter via ?project_id=.
        st, body = self._req("GET", "/api/sessions")
        self.assertEqual(st, 200)
        self.assertEqual(len(body["sessions"]), 5)

        st, body = self._req("GET", f"/api/sessions?project_id={self.proj_b['id']}")
        self.assertEqual(st, 200)
        self.assertEqual({s["id"] for s in body["sessions"]}, {self.beta_b, self.pup_b})

    def test_runs_launch_fences_project_id_and_write_cwd(self):
        captured = []

        def _fake_execute_launch(payload, **_kw):
            captured.append(dict(payload))
            return 202, {"ok": True, "run_id": "fake-run", "id": "harness:fake-run"}

        with mock.patch.object(_server, "_execute_launch", side_effect=_fake_execute_launch):
            # Beta A omitting project_id & cwd -> auto-stamps proj_a and defaults cwd to repo_a.
            st, _ = self._req(
                "POST",
                "/api/runs/launch",
                {"model": "deepseek", "permission_mode": "acceptEdits", "prompt": "do work"},
                headers=self._auth(self.tok_beta_a),
            )
            self.assertEqual(st, 202)
            self.assertEqual(captured[-1]["project_id"], self.proj_a["id"])
            self.assertEqual(captured[-1]["cwd"], str(self.repo_a))

            # Worktree inside root_cwd and rw extra_dir are allowed.
            for allowed_dir in (self.wt_a, self.extra_rw):
                st, _ = self._req(
                    "POST",
                    "/api/runs/launch",
                    {"model": "deepseek", "cwd": str(allowed_dir), "permission_mode": "acceptEdits", "prompt": "ok"},
                    headers=self._auth(self.tok_beta_a),
                )
                self.assertEqual(st, 202)

            # Mismatched project_id -> 403 cross_project_denied.
            st, body = self._req(
                "POST",
                "/api/runs/launch",
                {"model": "deepseek", "cwd": str(self.repo_a), "project_id": self.proj_b["id"], "permission_mode": "acceptEdits", "prompt": "escape"},
                headers=self._auth(self.tok_beta_a),
            )
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "cross_project_denied")

            # cwd outside write fence (repo_b, extra_ro, outside_dir) -> 403 outside_project_fence.
            for forbidden_dir in (self.repo_b, self.extra_ro, self.outside_dir):
                st, body = self._req(
                    "POST",
                    "/api/runs/launch",
                    {"model": "deepseek", "cwd": str(forbidden_dir), "permission_mode": "acceptEdits", "prompt": "escape"},
                    headers=self._auth(self.tok_pup_a),
                )
                self.assertEqual(st, 403)
                self.assertEqual(body["code"], "outside_project_fence")

    def test_reply_blocks_cross_project_and_out_of_fence_cwd(self):
        enc_b = urllib.parse.quote(self.beta_b, safe="")
        enc_a = urllib.parse.quote(self.pup_a, safe="")

        # Beta A / Pup A replying to Project B thread -> 403 cross_project_denied.
        for tok in (self.tok_beta_a, self.tok_pup_a):
            st, body = self._req("POST", f"/api/sessions/{enc_b}/reply", {"message": "hi"}, headers=self._auth(tok))
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "cross_project_denied")

        # Beta A replying to Project A thread with out-of-fence cwd -> 403 outside_project_fence.
        st, body = self._req(
            "POST",
            f"/api/sessions/{enc_a}/reply",
            {"message": "hi", "cwd": str(self.outside_dir)},
            headers=self._auth(self.tok_beta_a),
        )
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "outside_project_fence")

        # Same-project reply succeeds (202 with mocked warm pool).
        with mock.patch.object(_server._WARM_POOL, "send_message", return_value=None):
            st, body = self._req(
                "POST",
                f"/api/sessions/{enc_a}/reply",
                {"message": "continue task"},
                headers=self._auth(self.tok_beta_a),
            )
            self.assertEqual(st, 202)
            self.assertTrue(body["ok"])

    def test_projects_directory_restricted_to_alphas_and_human(self):
        for tok in (self.tok_beta_a, self.tok_pup_a):
            st, body = self._req("GET", "/api/projects/directory", headers=self._auth(tok))
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "alpha_only")

        for hdrs in (self._auth(self.tok_alpha_a), {}):
            st, body = self._req("GET", "/api/projects/directory", headers=hdrs)
            self.assertEqual(st, 200)
            self.assertEqual(len(body["projects"]), 2)

    def test_beta_council_consult_policy_and_mentions(self):
        # Pup always 403.
        st, body = self._req(
            "POST",
            "/api/council/ask",
            {"to_handle": "wolfe", "question": "help"},
            headers=self._auth(self.tok_pup_a),
        )
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "pup_council_consult_denied")

        # Beta default (allow_beta_council_consults=False) -> 403 beta_council_consult_disabled.
        st, body = self._req(
            "POST",
            "/api/council/ask",
            {"to_handle": "wolfe", "question": "help"},
            headers=self._auth(self.tok_beta_a),
        )
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "beta_council_consult_disabled")
        self.assertIn("Lead Alpha", body["error"])

        # _trigger_alpha_mentions suppressed for Beta when disabled, and always for Pup.
        fake_handler = _server.WolfeDenHandler.__new__(_server.WolfeDenHandler)
        meta_a = {"id": self.pup_a, "model": "deepseek", "label": "Pup A"}
        with mock.patch.object(_council, "consult_alpha", return_value={"id": "c_1"}) as m_consult:
            c_beta, _ = fake_handler._trigger_alpha_mentions(
                "Hey @wolfe check this", meta_a, str(self.repo_a),
                caller={"kind": "agent", "tier": "beta", "project_id": self.proj_a["id"]},
            )
            c_pup, _ = fake_handler._trigger_alpha_mentions(
                "Hey @wolfe check this", meta_a, str(self.repo_a),
                caller={"kind": "agent", "tier": "pup", "project_id": self.proj_a["id"]},
            )
            self.assertEqual(c_beta, [])
            self.assertEqual(c_pup, [])
            m_consult.assert_not_called()

        # Enable allow_beta_council_consults=True on Project A.
        _projects.update_project(self.proj_a["id"], {
            "bridge_policy": {**_projects.DEFAULT_BRIDGE_POLICY, "allow_beta_council_consults": True}
        })

        with mock.patch.object(_council, "consult_alpha", return_value={"id": "c_ok"}) as m_consult:
            # Allowed within own project & root_cwd.
            st, body = self._req(
                "POST",
                "/api/council/ask",
                {"to_handle": "wolfe", "question": "review design"},
                headers=self._auth(self.tok_beta_a),
            )
            self.assertEqual(st, 201)
            self.assertTrue(body["ok"])
            self.assertEqual(m_consult.call_args.kwargs["project_id"], self.proj_a["id"])
            self.assertEqual(m_consult.call_args.args[3], str(self.repo_a))

            # Cross-project project_id rejected.
            st, body = self._req(
                "POST",
                "/api/council/ask",
                {"to_handle": "wolfe", "question": "peek", "project_id": self.proj_b["id"]},
                headers=self._auth(self.tok_beta_a),
            )
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "cross_project_denied")

            # Outside-fence cwd rejected.
            st, body = self._req(
                "POST",
                "/api/council/ask",
                {"to_handle": "wolfe", "question": "peek", "cwd": str(self.outside_dir)},
                headers=self._auth(self.tok_beta_a),
            )
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "outside_project_fence")

            # Agent callers skip auto-mentions by default unless allow_mention_consult=True.
            m_consult.reset_mock()
            skipped, skipped_cids = fake_handler._trigger_alpha_mentions(
                "Hey @wolfe thoughts?", meta_a, str(self.outside_dir),
                caller={"kind": "agent", "tier": "beta", "project_id": self.proj_a["id"]},
            )
            self.assertEqual(skipped, [])
            self.assertEqual(skipped_cids, [])
            m_consult.assert_not_called()

            # _trigger_alpha_mentions allowed for Beta with explicit opt-in, pinned to own project & root_cwd.
            m_consult.reset_mock()
            consulted, cids = fake_handler._trigger_alpha_mentions(
                "Hey @wolfe thoughts?", meta_a, str(self.outside_dir),
                caller={"kind": "agent", "tier": "beta", "project_id": self.proj_a["id"]},
                allow_mention_consult=True,
            )
            self.assertEqual(consulted, ["wolfe"])
            self.assertEqual(cids, ["c_ok"])
            self.assertEqual(m_consult.call_args.kwargs["project_id"], self.proj_a["id"])
            self.assertEqual(m_consult.call_args.args[3], str(self.repo_a))

    def test_stack_proposal_rejects_beta_pup_and_authenticates_alpha_identity(self):
        payload = {"proposed_stack_id": "claude", "rationale": "better fit", "proposed_by_thread_id": "spoof:1", "proposed_by_alpha": "spoof"}

        # Beta and Pup get 403.
        for tok in (self.tok_beta_a, self.tok_pup_a):
            st, body = self._req("POST", f"/api/projects/{self.proj_a['id']}/stack-proposal", payload, headers=self._auth(tok))
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "alpha_only")

        # Alpha A cannot propose on Project B.
        st, body = self._req("POST", f"/api/projects/{self.proj_b['id']}/stack-proposal", payload, headers=self._auth(self.tok_alpha_a))
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "cross_project_denied")

        # Alpha A proposing on Project A gets authoritative identity stamped from token.
        st, body = self._req("POST", f"/api/projects/{self.proj_a['id']}/stack-proposal", payload, headers=self._auth(self.tok_alpha_a))
        self.assertEqual(st, 201)
        prop = body["proposal"]
        self.assertEqual(prop["proposed_by_thread_id"], self.alpha_a)
        self.assertEqual(prop["proposed_by_alpha"], "sara")

    def test_audit_m1_m2_project_mutations_and_launch_escalation_blocked(self):
        # M1: Agents cannot create, patch, delete, reassign, or resolve stack proposals.
        for tok in (self.tok_beta_a, self.tok_pup_a, self.tok_alpha_a):
            st, body = self._req("POST", "/api/projects", {"name": "Rogue", "root_cwd": str(self.repo_a)}, headers=self._auth(tok))
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "human_only")

            st, body = self._req("PATCH", f"/api/projects/{self.proj_a['id']}", {"isolation_mode": "advisory"}, headers=self._auth(tok))
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "human_only")

            st, body = self._req("DELETE", f"/api/projects/{self.proj_a['id']}", headers=self._auth(tok))
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "human_only")

            st, body = self._req("POST", "/api/projects/assign", {"thread_id": self.pup_a, "project_id": self.proj_b["id"]}, headers=self._auth(tok))
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "human_only")

            st, body = self._req("POST", f"/api/projects/{self.proj_a['id']}/stack-proposal/resolve", {"decision": "approve"}, headers=self._auth(tok))
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "human_only")

        # Beta/Pup cannot launch Lead Alpha seats.
        for tok in (self.tok_beta_a, self.tok_pup_a):
            st, body = self._req("POST", f"/api/projects/{self.proj_a['id']}/seat/launch", {}, headers=self._auth(tok))
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "alpha_only")

        # M2: Tier escalation and permission_mode escalation blocked on /api/runs/launch.
        for bad_tier in ("alpha", "beta"):
            st, body = self._req(
                "POST",
                "/api/runs/launch",
                {"model": "deepseek", "cwd": str(self.repo_a), "permission_mode": "acceptEdits", "tier": bad_tier, "prompt": "escalate"},
                headers=self._auth(self.tok_pup_a),
            )
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "tier_escalation_denied")

        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {"model": "deepseek", "cwd": str(self.repo_a), "permission_mode": "acceptEdits", "tier": "alpha", "prompt": "escalate"},
            headers=self._auth(self.tok_beta_a),
        )
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "tier_escalation_denied")

        for bad_mode in ("dontAsk", "auto"):
            st, body = self._req(
                "POST",
                "/api/runs/launch",
                {"model": "deepseek", "cwd": str(self.repo_a), "permission_mode": bad_mode, "tier": "pup", "prompt": "bypass"},
                headers=self._auth(self.tok_beta_a),
            )
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "permission_mode_denied")


# ---------------------------------------------------------------------------
# 3. PreToolUse Hook & Fence Events API
# ---------------------------------------------------------------------------


class TestPreToolUseHookAndFenceEvents(_HermeticM2Mixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=True)
        self.proj, _ = _projects.create_project({
            "name": "AcmeApp",
            "root_cwd": str(self.repo_a),
            "isolation_mode": "write_fenced",
            "extra_dirs": [
                {"path": str(self.extra_ro), "mode": "ro"},
                {"path": str(self.extra_rw), "mode": "rw"},
            ],
        })
        self.alpha_tid = self._seed_harness_session("alpha-h", cwd=self.repo_a, role="alpha", project_id=self.proj["id"])
        self.beta_tid = self._seed_harness_session("beta-h", cwd=self.repo_a, role="beta", project_id=self.proj["id"])
        self.tok_alpha = _server._issue_thread_token(self.alpha_tid, project_id=self.proj["id"], tier="alpha", alpha_handle="wolfe")
        self.tok_beta = _server._issue_thread_token(self.beta_tid, project_id=self.proj["id"], tier="beta")

    def tearDown(self):
        self._teardown_hermetic()

    def _run_hook(self, event: dict, *, project_id=None, thread_id=None):
        env = dict(os.environ)
        env["WOLFEPACK_PROJECTS_DIR"] = str(self.pdir)
        env["WOLFEDEN_PROJECT_ID"] = project_id if project_id is not None else self.proj["id"]
        env["WOLFEDEN_THREAD_ID"] = thread_id or self.beta_tid
        return subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input=json.dumps(event),
            text=True,
            capture_output=True,
            env=env,
            timeout=15,
        )

    def test_hook_write_fenced_strict_advisory_and_exemptions(self):
        # Allowed writes: root_cwd, worktree, extra_rw.
        for path in (self.repo_a / "a.py", self.wt_a / "b.py", self.extra_rw / "c.txt"):
            res = self._run_hook({"tool_name": "Edit", "tool_input": {"file_path": str(path)}, "cwd": str(self.repo_a)})
            self.assertEqual(res.returncode, 0, msg=res.stderr)

        # Allowed read in extra_ro.
        res = self._run_hook({"tool_name": "Read", "tool_input": {"file_path": str(self.extra_ro / "doc.md")}, "cwd": str(self.repo_a)})
        self.assertEqual(res.returncode, 0)

        # Blocked write in extra_ro and outside_dir (under temp dir -> NOT exempt!).
        for bad_write in (self.extra_ro / "nope.txt", self.outside_dir / "escape.py"):
            res = self._run_hook({"tool_name": "Write", "tool_input": {"file_path": str(bad_write)}, "cwd": str(self.repo_a)})
            self.assertEqual(res.returncode, 2)
            self.assertIn("Blocked by project fence (AcmeApp)", res.stderr)

        # Bash shell redirection outside write fence -> exit 2 in write_fenced.
        res = self._run_hook({
            "tool_name": "Bash",
            "tool_input": {"command": f"echo pwned > {self.outside_dir / 'redir.txt'}"},
            "cwd": str(self.repo_a),
        })
        self.assertEqual(res.returncode, 2)
        self.assertIn("Blocked by project fence", res.stderr)

        # Read outside fence in write_fenced -> exit 0 + audited.
        outside_file = self.outside_dir / "notes.txt"
        res = self._run_hook({"tool_name": "Read", "tool_input": {"file_path": str(outside_file)}, "cwd": str(self.repo_a)})
        self.assertEqual(res.returncode, 0)
        ev_data = _projects.list_fence_events(self.proj["id"])
        self.assertTrue(any(e["kind"] == "read_outside_fence" for e in ev_data["events"]))

        # Safe exemptions: scripts/set-preview.py and <temp>/wolfeden-scratch/note.md -> exit 0, not audited.
        count_before = ev_data["total"]
        set_preview = self.outside_dir / "scripts" / "set-preview.py"
        scratch_file = pathlib.Path(tempfile.gettempdir()) / "wolfeden-scratch" / "m2-test-note.md"
        res1 = self._run_hook({"tool_name": "Read", "tool_input": {"file_path": str(set_preview)}, "cwd": str(self.repo_a)})
        res2 = self._run_hook({"tool_name": "Write", "tool_input": {"file_path": str(scratch_file)}, "cwd": str(self.repo_a)})
        self.assertEqual(res1.returncode, 0)
        self.assertEqual(res2.returncode, 0)
        self.assertEqual(_projects.list_fence_events(self.proj["id"])["total"], count_before)

        # Protected .env inside scratch is NEVER exempt!
        secret_scratch = pathlib.Path(tempfile.gettempdir()) / "wolfeden-scratch" / ".env"
        res_sec = self._run_hook({"tool_name": "Write", "tool_input": {"file_path": str(secret_scratch)}, "cwd": str(self.repo_a)})
        self.assertEqual(res_sec.returncode, 2)

        # M7: Fake nested /wolfeden-scratch/ outside real system temp root is NOT exempt!
        fake_scratch = self.outside_dir / "wolfeden-scratch" / "spoof.txt"
        res_fake_scratch = self._run_hook({"tool_name": "Write", "tool_input": {"file_path": str(fake_scratch)}, "cwd": str(self.repo_a)})
        self.assertEqual(res_fake_scratch.returncode, 2)

        # M8: Tee-Object -FilePath and cp/mv/touch/sed -i/tar -C targeting outside dir are blocked!
        for shell_cmd in (
            f"echo hi | Tee-Object -FilePath {self.outside_dir / 'tee.txt'}",
            f"cp a.py {self.outside_dir / 'copied.py'}",
            f"mv a.py {self.outside_dir / 'moved.py'}",
            f"touch {self.outside_dir / 'touched.txt'}",
            f"sed -i s/a/b/ {self.outside_dir / 'sed.txt'}",
            f"tar -C {self.outside_dir} -xf bundle.tar",
        ):
            res_sh = self._run_hook({"tool_name": "Bash", "tool_input": {"command": shell_cmd}, "cwd": str(self.repo_a)})
            self.assertEqual(res_sh.returncode, 2, msg=f"Hook failed to block: {shell_cmd}")

        # Switch to strict mode: outside read is NOW exit 2!
        _projects.update_project(self.proj["id"], {"isolation_mode": "strict"})
        res_strict = self._run_hook({"tool_name": "Read", "tool_input": {"file_path": str(outside_file)}, "cwd": str(self.repo_a)})
        self.assertEqual(res_strict.returncode, 2)
        self.assertIn("Blocked by project fence", res_strict.stderr)

        # Switch to advisory mode: outside write warns on stderr and returns exit 0!
        _projects.update_project(self.proj["id"], {"isolation_mode": "advisory"})
        res_adv = self._run_hook({"tool_name": "Write", "tool_input": {"file_path": str(self.outside_dir / "adv.txt")}, "cwd": str(self.repo_a)})
        self.assertEqual(res_adv.returncode, 0)
        self.assertIn("Project fence warning", res_adv.stderr)

    def test_fence_events_http_ack_and_scanner_update_warning_count(self):
        # Post-turn scanner records an outside-fence read event.
        ev = _server._scan_tool_use_for_fence(
            self.proj["id"], self.beta_tid, "read_file", {"Path": str(self.outside_dir / "leak.txt")}, cwd=str(self.repo_a)
        )
        self.assertIsNotNone(ev)
        self.assertEqual(ev["kind"], "read_outside_fence")

        # GET /api/projects surfaces fence_warning_count == 1.
        with mock.patch.object(_server, "_list_sessions", return_value=[]):
            st, plist = self._req("GET", "/api/projects")
            self.assertEqual(st, 200)
            p_item = next(p for p in plist["projects"] if p["id"] == self.proj["id"])
            self.assertEqual(p_item["fence_warning_count"], 1)

        # GET /api/projects/<id>/fence-events?limit=50.
        st, fe = self._req("GET", f"/api/projects/{self.proj['id']}/fence-events?limit=50")
        self.assertEqual(st, 200)
        self.assertEqual(fe["unacked_count"], 1)
        self.assertEqual(len(fe["events"]), 1)

        # Beta cannot ack fence events -> 403.
        st, body = self._req(
            "POST",
            f"/api/projects/{self.proj['id']}/fence-events/ack",
            {},
            headers={"Authorization": f"Bearer {self.tok_beta}"},
        )
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "alpha_only")

        # Alpha can ack fence events -> fence_warning_count drops to 0.
        st, ack = self._req(
            "POST",
            f"/api/projects/{self.proj['id']}/fence-events/ack",
            {},
            headers={"Authorization": f"Bearer {self.tok_alpha}"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(ack["acked_count"], 1)
        self.assertEqual(ack["fence_warning_count"], 0)

        with mock.patch.object(_server, "_list_sessions", return_value=[]):
            st, plist = self._req("GET", "/api/projects")
            p_item = next(p for p in plist["projects"] if p["id"] == self.proj["id"])
            self.assertEqual(p_item["fence_warning_count"], 0)


# ---------------------------------------------------------------------------
# 4. Preset Auto-Detection & Protected Manifest Fields
# ---------------------------------------------------------------------------


class TestPresetAutoDetectionAndManifest(_HermeticM2Mixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=False)

    def tearDown(self):
        self._teardown_hermetic()

    def test_auto_detect_presets_on_create_project(self):
        empty_dir = self.root / "empty_repo"
        empty_dir.mkdir()
        p_empty, _ = _projects.create_project({"name": "Empty", "root_cwd": str(empty_dir)})
        self.assertEqual(p_empty["permission_delegation"]["presets"], ["shell-inspect"])
        self.assertEqual(p_empty["permission_delegation"]["mode"], "beta_delegated")

        # Git worktree (.git file) + Go + Deno + Python.
        poly_dir = self.root / "poly_repo"
        poly_dir.mkdir()
        (poly_dir / ".git").write_text("gitdir: ../main/.git/worktrees/poly\n", encoding="utf-8")
        (poly_dir / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        (poly_dir / "deno.json").write_text("{}\n", encoding="utf-8")
        (poly_dir / "go.mod").write_text("module example.com/x\n", encoding="utf-8")
        p_poly, _ = _projects.create_project({"name": "Poly", "root_cwd": str(poly_dir)})
        self.assertEqual(
            p_poly["permission_delegation"]["presets"],
            ["git-local", "python-dev", "web-deno-node", "go-dev", "shell-inspect"],
        )

        # In-repo override CANNOT override permission_delegation!
        _write_json(poly_dir / ".wolfepack" / "project.json", {
            "description": "Team desc",
            "permission_delegation": {"mode": "alpha_auto", "presets": ["shell-inspect"]},
        })
        loaded = _projects.get_project(p_poly["id"])
        self.assertEqual(loaded["description"], "Team desc")
        self.assertEqual(loaded["permission_delegation"]["mode"], "beta_delegated")
        self.assertIn("git-local", loaded["permission_delegation"]["presets"])


# ---------------------------------------------------------------------------
# 5. Tier-1 0ms Auto-Approve & Project Permissions API
# ---------------------------------------------------------------------------


class TestTier1AutoApproveAndPermissionsApi(_HermeticM2Mixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=True)
        # repo_a already has .git + requirements.txt -> git-local, python-dev, shell-inspect.
        # wp-h9q.7: the Tier-1 auto-approve expectations (presets 0ms, novel
        # cargo command queued at Tier 2) are strict-mode behaviour; opt this
        # fixture into strict_allowlist (presets still auto-detect from repo_a).
        self.proj, _ = _projects.create_project({
            "name": "PyGitProj",
            "root_cwd": str(self.repo_a),
            "permission_delegation": {"gate0_mode": "strict_allowlist"},
        })
        self.pup_tid = self._seed_harness_session("pup-t1", cwd=self.repo_a, role="pup", project_id=self.proj["id"])
        self.beta_tid = self._seed_harness_session("beta-t1", cwd=self.repo_a, role="beta", project_id=self.proj["id"])
        self.alpha_tid = self._seed_harness_session("alpha-t1", cwd=self.repo_a, role="alpha", project_id=self.proj["id"])
        self.tok_pup = _server._issue_thread_token(self.pup_tid, project_id=self.proj["id"], tier="pup")
        self.tok_beta = _server._issue_thread_token(self.beta_tid, project_id=self.proj["id"], tier="beta")
        self.tok_alpha = _server._issue_thread_token(self.alpha_tid, project_id=self.proj["id"], tier="alpha", alpha_handle="sara")

    def tearDown(self):
        self._teardown_hermetic()

    def _make_worker(self):
        w = _server._WarmWorker(
            session_key=self.pup_tid,
            source="harness",
            session_id="11111111-1111-4111-8111-111111111111",
            cwd=str(self.repo_a),
            run_id="pup-t1",
        )
        w.send_control_response = mock.MagicMock()
        return w

    def _ctrl_req(self, req_id: str, tool_name: str, tool_input: dict, **extra):
        req = {"subtype": "can_use_tool", "tool_name": tool_name, "input": tool_input}
        req.update(extra)
        return {"type": "control_request", "request_id": req_id, "request": req}

    def test_tier1_auto_approves_presets_and_custom_rules_until_ceo_revoke(self):
        w = self._make_worker()

        # Preset commands auto-approve at 0ms without queuing in _APPROVALS.
        w._handle_control_request(self._ctrl_req("r1", "Bash", {"command": "git status"}))
        w._handle_control_request(self._ctrl_req("r2", "Bash", {"command": "python -m unittest tests.test_projects_v2"}))
        self.assertEqual(w.send_control_response.call_count, 2)
        self.assertEqual(_server._APPROVALS.count_for_session(self.pup_tid), 0)

        # Audit recorded in permissions.json.
        st, pdata = self._req("GET", f"/api/projects/{self.proj['id']}/permissions")
        self.assertEqual(st, 200)
        auto_entries = [a for a in pdata["audit"] if a["decision"] == "auto_approved"]
        self.assertGreaterEqual(len(auto_entries), 2)

        # Novel command queues as Tier 2.
        w._handle_control_request(self._ctrl_req("r3", "Bash", {"command": "cargo test --lib"}))
        self.assertEqual(w.send_control_response.call_count, 2)
        pending = _server._APPROVALS.list_for_session(self.pup_tid)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["permission_tier"], 2)
        self.assertFalse(pending[0]["human_only"])

        # Add custom project rule via HTTP API (Beta allowed in beta_delegated mode; Pup gets 403).
        st, body = self._req(
            "POST",
            f"/api/projects/{self.proj['id']}/permissions/rules",
            {"rule": "Bash(cargo test:*)"},
            headers={"Authorization": f"Bearer {self.tok_pup}"},
        )
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "pup_approval_denied")

        st, created = self._req(
            "POST",
            f"/api/projects/{self.proj['id']}/permissions/rules",
            {"rule": "Bash(cargo test:*)", "reason": "Run Rust tests"},
            headers={"Authorization": f"Bearer {self.tok_beta}"},
        )
        self.assertEqual(st, 201)
        rule_id = created["rule"]["id"]

        # Now cargo test auto-approves at Tier 1!
        w._handle_control_request(self._ctrl_req("r4", "Bash", {"command": "cargo test --lib"}))
        self.assertEqual(w.send_control_response.call_count, 3)

        # Beta cannot revoke rule -> 403.
        st, _ = self._req(
            "DELETE",
            f"/api/projects/{self.proj['id']}/permissions/rules/{rule_id}",
            headers={"Authorization": f"Bearer {self.tok_beta}"},
        )
        self.assertEqual(st, 403)

        # CEO 1-click revoke -> 200; cargo test falls back to Tier 2!
        st, rev = self._req("DELETE", f"/api/projects/{self.proj['id']}/permissions/rules/{rule_id}")
        self.assertEqual(st, 200)
        self.assertEqual(rev["revoked"]["id"], rule_id)

        _server._APPROVALS.clear_session(self.pup_tid)
        w._handle_control_request(self._ctrl_req("r5", "Bash", {"command": "cargo test --lib"}))
        self.assertEqual(w.send_control_response.call_count, 3)
        self.assertEqual(_server._APPROVALS.count_for_session(self.pup_tid), 1)


# ---------------------------------------------------------------------------
# 6. Tier-2 Delegation & Tier-3 Hard Human-Only Guardrails
# ---------------------------------------------------------------------------


class TestTier2DelegationAndTier3Guardrails(_HermeticM2Mixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=True)
        # wp-h9q.7: Tier-2 queueing expectations (novel cargo command queues
        # instead of auto-approving) are strict-mode behaviour; opt ProjA into
        # strict_allowlist. ProjB and the Tier-3 guardrail checks stay mode-
        # independent (red lines fire identically under both modes).
        self.proj_a, _ = _projects.create_project({
            "name": "ProjA",
            "root_cwd": str(self.repo_a),
            "permission_delegation": {"gate0_mode": "strict_allowlist"},
        })
        self.proj_b, _ = _projects.create_project({"name": "ProjB", "root_cwd": str(self.repo_b)})

        self.alpha_a = self._seed_harness_session("alpha-t2", cwd=self.repo_a, role="alpha", project_id=self.proj_a["id"])
        self.beta_a = self._seed_harness_session("beta-t2", cwd=self.repo_a, role="beta", project_id=self.proj_a["id"])
        self.pup_a = self._seed_harness_session("pup-t2", cwd=self.repo_a, role="pup", project_id=self.proj_a["id"])
        self.beta_b = self._seed_harness_session("beta-b2", cwd=self.repo_b, role="beta", project_id=self.proj_b["id"])

        self.tok_alpha_a = _server._issue_thread_token(self.alpha_a, project_id=self.proj_a["id"], tier="alpha", alpha_handle="sara")
        self.tok_beta_a = _server._issue_thread_token(self.beta_a, project_id=self.proj_a["id"], tier="beta")
        self.tok_pup_a = _server._issue_thread_token(self.pup_a, project_id=self.proj_a["id"], tier="pup")
        self.tok_beta_b = _server._issue_thread_token(self.beta_b, project_id=self.proj_b["id"], tier="beta")

        self.worker = _server._WarmWorker(
            session_key=self.pup_a,
            source="harness",
            session_id="11111111-1111-4111-8111-111111111111",
            cwd=str(self.repo_a),
            run_id="pup-t2",
        )
        self.worker.is_alive = mock.MagicMock(return_value=True)
        self.worker.send_control_response = mock.MagicMock()
        self._stack.enter_context(mock.patch.object(_server._WARM_POOL, "get_worker", return_value=self.worker))

    def tearDown(self):
        self._teardown_hermetic()

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def _queue_req(self, req_id: str, tool_name: str, tool_input: dict, **extra):
        req = {"subtype": "can_use_tool", "tool_name": tool_name, "input": tool_input}
        req.update(extra)
        self.worker._handle_control_request({"type": "control_request", "request_id": req_id, "request": req})

    def test_tier2_beta_allow_for_project_pup_denied_and_modes(self):
        enc_pup = urllib.parse.quote(self.pup_a, safe="")
        self._queue_req("req-cargo", "Bash", {"command": "cargo build --release"})

        # Pup gets 403 on GET /approvals and POST /approvals/<id>.
        st, body = self._req("GET", f"/api/projects/{self.proj_a['id']}/approvals", headers=self._auth(self.tok_pup_a))
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "pup_approval_denied")

        st, body = self._req("POST", f"/api/sessions/{enc_pup}/approvals/req-cargo", {"action": "allow_once"}, headers=self._auth(self.tok_pup_a))
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "pup_approval_denied")

        # Beta from Project B gets 403 cross_project_denied.
        st, body = self._req("POST", f"/api/sessions/{enc_pup}/approvals/req-cargo", {"action": "allow_once"}, headers=self._auth(self.tok_beta_b))
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "cross_project_denied")

        # Beta A sees the pending request on GET /api/projects/<id>/approvals.
        st, q = self._req("GET", f"/api/projects/{self.proj_a['id']}/approvals", headers=self._auth(self.tok_beta_a))
        self.assertEqual(st, 200)
        self.assertEqual(q["count"], 1)
        self.assertEqual(q["approvals"][0]["request_id"], "req-cargo")

        # Beta A approves with allow_for_project -> sends allow + persists rule with Beta attribution!
        st, res = self._req(
            "POST",
            f"/api/sessions/{enc_pup}/approvals/req-cargo",
            {"action": "allow_for_project"},
            headers=self._auth(self.tok_beta_a),
        )
        self.assertEqual(st, 200)
        self.assertTrue(res["saved"])
        self.assertEqual(res["project_rule"]["added_by_tier"], "beta")
        self.assertEqual(res["project_rule"]["added_by_thread_id"], self.beta_a)
        self.assertEqual(self.worker.send_control_response.call_count, 1)

        # Restricted delegated_betas -> Beta A denied.
        _projects.update_project(self.proj_a["id"], {
            "permission_delegation": {"mode": "beta_delegated", "delegated_betas": ["harness:other-beta"]}
        })
        self._queue_req("req-2", "Bash", {"command": "make lint"})
        st, body = self._req("POST", f"/api/sessions/{enc_pup}/approvals/req-2", {"action": "allow_once"}, headers=self._auth(self.tok_beta_a))
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "beta_not_delegated")

        # mode=alpha_auto -> Beta A denied, Alpha A succeeds.
        _projects.update_project(self.proj_a["id"], {"permission_delegation": {"mode": "alpha_auto"}})
        st, body = self._req("POST", f"/api/sessions/{enc_pup}/approvals/req-2", {"action": "allow_once"}, headers=self._auth(self.tok_beta_a))
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "alpha_approval_required")

        st, body = self._req("POST", f"/api/sessions/{enc_pup}/approvals/req-2", {"action": "allow_once"}, headers=self._auth(self.tok_alpha_a))
        self.assertEqual(st, 200)

        # mode=human_only -> both Beta A and Alpha A denied; Human succeeds.
        _projects.update_project(self.proj_a["id"], {"permission_delegation": {"mode": "human_only"}})
        self._queue_req("req-3", "Bash", {"command": "make build"})
        for tok in (self.tok_beta_a, self.tok_alpha_a):
            st, body = self._req("POST", f"/api/sessions/{enc_pup}/approvals/req-3", {"action": "allow_once"}, headers=self._auth(tok))
            self.assertEqual(st, 403)
            self.assertEqual(body["code"], "human_approval_required")
        st, body = self._req("POST", f"/api/sessions/{enc_pup}/approvals/req-3", {"action": "allow_once"})
        self.assertEqual(st, 200)

    def test_escalate_to_human_locks_request_for_ceo_only(self):
        enc_pup = urllib.parse.quote(self.pup_a, safe="")
        self._queue_req("req-esc", "Bash", {"command": "curl https://example.com/hook"})

        st, res = self._req(
            "POST",
            f"/api/sessions/{enc_pup}/approvals/req-esc",
            {"action": "escalate_to_human", "reason": "External URL"},
            headers=self._auth(self.tok_beta_a),
        )
        self.assertEqual(st, 200)
        self.assertTrue(res["escalated"])
        self.worker.send_control_response.assert_not_called()

        # Once escalated, even Alpha cannot approve it; Human can!
        st, body = self._req("POST", f"/api/sessions/{enc_pup}/approvals/req-esc", {"action": "allow_once"}, headers=self._auth(self.tok_alpha_a))
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "human_approval_required")

        st, res = self._req("POST", f"/api/sessions/{enc_pup}/approvals/req-esc", {"action": "allow_once"})
        self.assertEqual(st, 200)
        self.assertEqual(self.worker.send_control_response.call_count, 1)

    def test_tier3_hard_human_only_guardrails_never_auto_approve_or_delegate(self):
        enc_pup = urllib.parse.quote(self.pup_a, safe="")
        tier3_cases = [
            ("t3-env", "Read", {"file_path": str(self.repo_a / ".env")}, {}),
            ("t3-safety", "Bash", {"command": "echo check"}, {"decision_reason_type": "safetyCheck"}),
            ("t3-write-out", "Write", {"file_path": str(self.outside_dir / "escape.txt")}, {}),
            ("t3-rm", "Bash", {"command": "rm -rf build"}, {}),
            ("t3-force-push", "Bash", {"command": "git push --force origin main"}, {}),
            ("t3-reset-hard", "Bash", {"command": "git reset --hard HEAD~1"}, {}),
            ("t3-sudo", "Bash", {"command": "sudo apt update"}, {}),
            ("t3-doctl", "Bash", {"command": "doctl apps update 123 --spec spec.yaml"}, {}),
            ("t3-chain-rm", "Bash", {"command": "git status && rm -rf tmp"}, {}),
        ]

        for req_id, tool_name, tool_input, extra in tier3_cases:
            self._queue_req(req_id, tool_name, tool_input, **extra)
            self.worker.send_control_response.assert_not_called()

            entry = _server._APPROVALS.get(self.pup_a, req_id)
            self.assertIsNotNone(entry, msg=f"{req_id} must queue as Tier 3, never auto-approve")
            self.assertEqual(entry["public"]["permission_tier"], 3, msg=req_id)
            self.assertTrue(entry["public"]["human_only"], msg=req_id)

            # Both Alpha and Beta get 403 human_approval_required on allow_once and allow_for_project!
            for tok in (self.tok_alpha_a, self.tok_beta_a):
                for act in ("allow_once", "allow_for_project"):
                    st, body = self._req(
                        "POST",
                        f"/api/sessions/{enc_pup}/approvals/{req_id}",
                        {"action": act},
                        headers=self._auth(tok),
                    )
                    self.assertEqual(st, 403, msg=f"{req_id} {act}")
                    self.assertEqual(body["code"], "human_approval_required", msg=f"{req_id} {act}")

        # Human/CEO CAN approve a Tier-3 request with allow_once.
        st, res = self._req("POST", f"/api/sessions/{enc_pup}/approvals/t3-force-push", {"action": "allow_once"})
        self.assertEqual(st, 200)
        self.assertEqual(self.worker.send_control_response.call_count, 1)

        # Tier-3 rules and broad interpreter/wrapper rules cannot be added via API (400).
        for bad_rule in (
            "Bash(rm:*)",
            "Bash(git push --force:*)",
            "Read(//**/.env)",
            "Bash(python:*)",
            "Bash(git:*)",
            "Bash(find:*)",
            "Bash(xargs:*)",
            "Bash(env:*)",
            "Bash(timeout:*)",
            "Bash(python -c:*)",
        ):
            st, _ = self._req("POST", f"/api/projects/{self.proj_a['id']}/permissions/rules", {"rule": bad_rule})
            self.assertEqual(st, 400, msg=f"bad_rule={bad_rule} must be rejected")

    def test_audit_m3_m5_m6_hardened_presets_wrappers_and_shell_writes(self):
        # M3: find -delete / find -exec and git worktree add ../pwn NEVER Tier-1 auto-approve.
        ev_find_del = _permissions.evaluate_project_permission(self.proj_a, "Bash", {"command": "find . -delete"}, cwd=str(self.repo_a))
        self.assertEqual(ev_find_del["tier"], 3)

        ev_find_exec = _permissions.evaluate_project_permission(self.proj_a, "Bash", {"command": "find . -exec rm {} +"}, cwd=str(self.repo_a))
        self.assertEqual(ev_find_exec["tier"], 3)

        ev_wt_escape = _permissions.evaluate_project_permission(self.proj_a, "Bash", {"command": "git worktree add ../pwn"}, cwd=str(self.repo_a))
        self.assertNotEqual(ev_wt_escape["tier"], 1)

        # M5: Lone &, newline chains, and wrapper commands (timeout/env) trigger Tier 3.
        for cmd in (
            "ls . & rm -rf /",
            "ls .\nrm -rf /",
            "timeout 5 sudo id",
            "env FOO=1 rm -rf build",
            "xargs rm -rf",
        ):
            ev = _permissions.evaluate_project_permission(self.proj_a, "Bash", {"command": cmd}, cwd=str(self.repo_a))
            self.assertEqual(ev["tier"], 3, msg=f"Expected Tier 3 for: {cmd}")

        # M6: Shell file mutations (cp/mv/touch/sed -i/tar -C/Tee-Object) outside fence trigger Tier 3.
        for cmd in (
            f"cp a.py {self.outside_dir / 'x.py'}",
            f"mv a.py {self.outside_dir / 'x.py'}",
            f"touch {self.outside_dir / 'x.txt'}",
            f"sed -i s/a/b/ {self.outside_dir / 'x.txt'}",
            f"tar -C {self.outside_dir} -xf x.tar",
            f"echo hi | Tee-Object -FilePath {self.outside_dir / 'x.txt'}",
        ):
            ev = _permissions.evaluate_project_permission(self.proj_a, "Bash", {"command": cmd}, cwd=str(self.repo_a))
            self.assertEqual(ev["tier"], 3, msg=f"Expected Tier 3 out-of-fence write for: {cmd}")


# ---------------------------------------------------------------------------
# 9. wp-h9q.7 Gate 0 mode configuration: default, validation, persistence,
#    partial-patch non-relaxation and the Den Lead relaxation guard.
# ---------------------------------------------------------------------------


class TestGate0ModeConfiguration(_HermeticM2Mixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=True)
        # Bare project: no permission_delegation in the create payload at all.
        self.proj, _ = _projects.create_project({"name": "G0Proj", "root_cwd": str(self.repo_a)})

    def tearDown(self):
        # The den-lead seat can live in the process-wide sandbox home; remove
        # it so no later test class inherits this fixture's Den Lead binding.
        try:
            _projects._resolve_den_lead_path().unlink(missing_ok=True)
        except Exception:
            pass
        self._teardown_hermetic()

    def _set_mode(self, mode: str) -> dict:
        _projects.update_project(
            self.proj["id"], {"permission_delegation": {"gate0_mode": mode}}
        )
        return _projects.get_project(self.proj["id"])

    def test_default_gate0_mode_is_autonomous_in_fence(self):
        rec = _projects.get_project(self.proj["id"])
        self.assertEqual(rec["permission_delegation"]["gate0_mode"], "autonomous_in_fence", rec)
        st, pdata = self._req("GET", f"/api/projects/{self.proj['id']}/permissions")
        self.assertEqual(st, 200)
        self.assertEqual(pdata["gate0_mode"], "autonomous_in_fence")
        self.assertIn("autonomous_in_fence", pdata["valid_gate0_modes"])
        self.assertIn("strict_allowlist", pdata["valid_gate0_modes"])

    def test_invalid_gate0_mode_rejected_by_strict_validation(self):
        with self.assertRaises(ValueError):
            _projects.create_project({
                "name": "BadG0",
                "root_cwd": str(self.repo_a),
                "permission_delegation": {"gate0_mode": "yolo"},
            })
        with self.assertRaises(ValueError):
            _projects.update_project(
                self.proj["id"], {"permission_delegation": {"gate0_mode": "yolo"}}
            )
        # The record is untouched after the refused update.
        rec = _projects.get_project(self.proj["id"])
        self.assertEqual(rec["permission_delegation"]["gate0_mode"], "autonomous_in_fence", rec)

    def test_toggle_persists_both_directions(self):
        rec = self._set_mode("strict_allowlist")
        self.assertEqual(rec["permission_delegation"]["gate0_mode"], "strict_allowlist")
        rec = self._set_mode("autonomous_in_fence")
        self.assertEqual(rec["permission_delegation"]["gate0_mode"], "autonomous_in_fence")
        # An explicit HTTP PATCH as the human persists the same way.
        st, body = self._req("PATCH", f"/api/projects/{self.proj['id']}", {
            "permission_delegation": {"gate0_mode": "strict_allowlist"},
        })
        self.assertEqual(st, 200, body)
        rec = _projects.get_project(self.proj["id"])
        self.assertEqual(rec["permission_delegation"]["gate0_mode"], "strict_allowlist")

    def test_partial_delegation_patch_never_relaxes_strict(self):
        self._set_mode("strict_allowlist")
        # A partial permission_delegation patch that omits gate0_mode must not
        # silently drop a strict project back to the default mode.
        _projects.update_project(
            self.proj["id"], {"permission_delegation": {"mode": "beta_delegated"}}
        )
        rec = _projects.get_project(self.proj["id"])
        self.assertEqual(rec["permission_delegation"]["gate0_mode"], "strict_allowlist", rec)

    def test_den_lead_cannot_relax_strict_mode_over_http(self):
        self._set_mode("strict_allowlist")
        # A Den Lead caller is only honoured for the thread bound in the
        # den-lead seat file: _resolve_caller_from_headers fails closed and
        # demotes an unbound tier="den_lead" token to pup, so bind first.
        tid = self._seed_harness_session("den-g0", cwd=self.repo_a, role="den_lead")
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": tid})
        tok = _server._issue_thread_token(tid, project_id="", tier="den_lead")
        headers = {"Authorization": f"Bearer {tok}"}
        st, body = self._req("PATCH", f"/api/projects/{self.proj['id']}", {
            "permission_delegation": {"gate0_mode": "autonomous_in_fence"},
        }, headers=headers)
        self.assertEqual(st, 403)
        self.assertEqual(body["code"], "human_approval_required")
        # The record stays strict after the refused relaxation.
        rec = _projects.get_project(self.proj["id"])
        self.assertEqual(rec["permission_delegation"]["gate0_mode"], "strict_allowlist", rec)
        # Control: tightening (autonomous -> strict) stays within Den Lead
        # authority and returns 200.
        self._set_mode("autonomous_in_fence")
        st, body = self._req("PATCH", f"/api/projects/{self.proj['id']}", {
            "permission_delegation": {"gate0_mode": "strict_allowlist"},
        }, headers=headers)
        self.assertEqual(st, 200, body)


if __name__ == "__main__":
    unittest.main()
