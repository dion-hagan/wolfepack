#!/usr/bin/env python3
"""Track 1 Milestone 3 test suite: Alpha-to-Alpha Bridge & project-bridge skill.

Covers every M3 deliverable end-to-end (stdlib-only, 100% hermetic):
1. Bridge store (`packages/wolfeden/bridge.py`): Spec §2.5 schema, validation, target
   resolution (id, slug, #slug), `WOLFEPACK_BRIDGE_LOG_PATH` + hermetic guard, policy
   enforcement, hop-limit loop breaker, restart-safe cooldown guard, unread count in
   `projects.enrich_projects()`, and envelope/reply/hint formatters.
2. Bridge HTTP endpoints (`packages/wolfeden/server.py`):
   - `POST /api/projects/<target>/bridge/inbox` (no wake)
   - `POST /api/projects/<target>/bridge/dispatch` (live seat wake + fresh seat boot +
     same-persona cross-project `Sara@AcmeApp -> Sara@WolfePack`)
   - Hop-limit `429`, cooldown `429` (`retry_after_sec`), policy-disabled `403`
   - `GET /api/projects/<target>/bridge/inbox` (`?status=unread|all`, auth matrix)
   - `POST /api/projects/<target>/bridge/<bridge_id>/reply` (status updates + reply routing)
   - `GET /api/bridge/log` (Human vs Alpha scoping vs Beta/Pup `403`)
   - Beta & Pup `403` across all bridge endpoints
   - Next-turn 1-line unread inbox hint in `_post_reply` (Lead Alpha only, unread > 0)
   - `DEMO_MODE` guards
3. Cross-provider skill validation for `skills/project-bridge/SKILL.md`.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Standalone-run bootstrap: activate the shared sandbox before the backend imports.
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council  # noqa: E402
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


def _load_sync_skills():
    spec = importlib.util.spec_from_file_location(
        "sync_skills_m3_test", ROOT / "scripts" / "sync-skills.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _HermeticM3Mixin:
    """Isolates all WolfeDen + Bridge state in a TemporaryDirectory and runs a local HTTP server."""

    def _setup_hermetic(self, *, start_http=True):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = pathlib.Path(self._tmp.name)
        self.index_path = self.root / "wolfeden-projects.json"
        self.pdir = self.root / "projects"
        self.log_path = self.root / "bridge-log.jsonl"
        self.tokens_path = self.root / "runtime-tokens.json"
        self.runs_dir = self.root / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "wolfeden.json"
        self.alphas_path = self.root / "wolfeden-alphas.json"
        self.profiles_path = self.root / "wolfeden-profiles.json"

        _write_json(self.config_path, {"warm_sessions_enabled": True})
        _write_json(
            self.alphas_path,
            {
                "alphas": [
                    {
                        "handle": "sara",
                        "name": "Sara",
                        "gender": "she/her",
                        "traits": ["calm", "decisive"],
                        "model": "claude-opus",
                    },
                    {
                        "handle": "wolfe",
                        "name": "Wolfe",
                        "gender": "he/him",
                        "traits": ["direct"],
                        "model": "claude-opus",
                    },
                ]
            },
        )

        self.repo_bs = self.root / "repo_acme-app"
        self.repo_bs.mkdir(parents=True, exist_ok=True)
        self.repo_wp = self.root / "repo_wolfepack"
        self.repo_wp.mkdir(parents=True, exist_ok=True)
        self.repo_gm = self.root / "repo_gamma"
        self.repo_gm.mkdir(parents=True, exist_ok=True)

        self._stack = contextlib.ExitStack()
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_PATH", self.index_path))
        self._stack.enter_context(mock.patch.object(_projects, "PROJECTS_DIR", self.pdir))
        self._stack.enter_context(mock.patch.object(_bridge, "BRIDGE_LOG_PATH", self.log_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNTIME_TOKENS_PATH", self.tokens_path))
        self._stack.enter_context(mock.patch.object(_server, "RUNS_DIR", self.runs_dir))
        self._stack.enter_context(mock.patch.object(_server, "EXTRA_RUNS_DIRS", []))
        self._stack.enter_context(mock.patch.object(_server, "WOLFEDEN_CONFIG_PATH", self.config_path))
        self._stack.enter_context(mock.patch.object(_council, "ALPHAS_PATH", self.alphas_path))
        self._stack.enter_context(mock.patch.object(_providers, "PROFILES_PATH", self.profiles_path))
        self._stack.enter_context(mock.patch.object(_server, "DEMO_MODE", False))
        self._stack.enter_context(
            mock.patch.dict(
                os.environ,
                {
                    "WOLFEPACK_PROJECTS_DIR": str(self.pdir),
                    "WOLFEPACK_BRIDGE_LOG_PATH": str(self.log_path),
                    "WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.tokens_path),
                },
            )
        )

        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()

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
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()
        self._stack.close()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body=None, *, headers=None):
        url = self.base_url + path
        if headers is None:
            # headers=None models a Human/CEO browser request; agents pass explicit
            # headers. H9 gates every mutating route behind the human session token
            # (or a Bearer agent token), and the bridge audit log refuses anonymous
            # readers, so tokenless owner-browser calls would 401.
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

    def _auth_header(self, thread_id: str, *, project_id: str, tier: str, alpha_handle: str = "") -> dict:
        tok = _server._issue_thread_token(
            thread_id, project_id=project_id, tier=tier, alpha_handle=alpha_handle
        )
        return {"Authorization": f"Bearer {tok}"}

    def _seed_harness_session(
        self,
        run_id: str,
        *,
        cwd: pathlib.Path,
        role: str,
        project_id: str = "",
        status: str = "done",
        label: str = "",
    ) -> str:
        meta = {
            "run_id": run_id,
            "label": label or run_id,
            "role": role,
            "model": "deepseek",
            "resolved_model": "OpenRouter/deepseek/deepseek-v4.1-flash",
            "cwd": str(cwd),
            "permission_mode": "acceptEdits",
            "status": status,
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
# 1. Bridge Store Unit Tests
# ---------------------------------------------------------------------------


class TestBridgeStoreUnit(_HermeticM3Mixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=False)
        self.bs, _ = _projects.create_project(
            {
                "name": "AcmeApp",
                "slug": "acme-app",
                "root_cwd": str(self.repo_bs),
                "lead_alpha_handle": "wolfe",
            }
        )
        self.wp, _ = _projects.create_project(
            {
                "name": "WolfePack",
                "slug": "wolfepack",
                "root_cwd": str(self.repo_wp),
                "lead_alpha_handle": "sara",
            }
        )

    def tearDown(self):
        self._teardown_hermetic()

    def test_record_schema_validation_and_target_resolution(self):
        # Target resolution by id, slug, mixed-case slug, #slug, and unknown.
        self.assertEqual(_bridge.resolve_project_target(self.wp["id"])["id"], self.wp["id"])
        self.assertEqual(_bridge.resolve_project_target("wolfepack")["id"], self.wp["id"])
        self.assertEqual(_bridge.resolve_project_target("WolfePack")["id"], self.wp["id"])
        self.assertEqual(_bridge.resolve_project_target("#wolfepack")["id"], self.wp["id"])
        self.assertIsNone(_bridge.resolve_project_target("no-such-project"))

        # Validation failures.
        for bad in (
            {"subject": "", "body": "ok"},
            {"subject": "x" * 121, "body": "ok"},
            {"subject": "ok", "body": ""},
            {"subject": "ok", "body": "x" * (_bridge.MAX_BODY_LEN + 1)},
            {"subject": "ok", "body": "ok", "kind": "invalid_kind"},
            {"subject": "ok", "body": "ok", "priority": "critical"},
            {"subject": "ok", "body": "ok", "hop_count": True},
            {"subject": "ok", "body": "ok", "hop_count": 0},
            {"subject": "ok", "body": "ok", "hop_count": "2"},
            {"subject": "ok", "body": "ok", "refs": "not-a-list"},
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad}"):
                _bridge.normalize_bridge_payload(bad, mode="inbox")

        # Valid record creation matches Spec §2.5 and caps refs at 20.
        many_refs = [f"file_{i}.py" for i in range(25)]
        rec = _bridge.create_bridge_message(
            self.wp,
            {
                "kind": "bug_report",
                "priority": "high",
                "subject": "Archive state resets on reload",
                "body": "Repro: archive 2 threads and refresh.",
                "refs": many_refs,
            },
            mode="inbox",
            from_project_id=self.bs["id"],
            from_project_name="AcmeApp",
            from_alpha_handle="wolfe",
            from_thread_id="harness:wolfe-bs",
            to_thread_id="harness:sara-wp",
        )
        self.assertRegex(rec["id"], r"^brg_[0-9a-f]+$")
        self.assertEqual(rec["mode"], "inbox")
        self.assertEqual(rec["from_project_id"], self.bs["id"])
        self.assertEqual(rec["from_project_name"], "AcmeApp")
        self.assertEqual(rec["from_alpha_handle"], "wolfe")
        self.assertEqual(rec["from_thread_id"], "harness:wolfe-bs")
        self.assertEqual(rec["to_project_id"], self.wp["id"])
        self.assertEqual(rec["to_project_name"], "WolfePack")
        self.assertEqual(rec["to_alpha_handle"], "sara")
        self.assertEqual(rec["to_thread_id"], "harness:sara-wp")
        self.assertEqual(rec["kind"], "bug_report")
        self.assertEqual(rec["priority"], "high")
        self.assertEqual(len(rec["refs"]), 20)
        self.assertEqual(rec["hop_count"], 1)
        self.assertEqual(rec["status"], "unread")
        self.assertIsNone(rec["reply"])
        self.assertTrue(rec["created_at"].endswith("Z"))
        self.assertIsNone(rec["resolved_at"])

        # Enrich projects surfaces unread_inbox_count cleanly.
        enriched = _projects.enrich_projects(_projects.load_projects_state(), [])
        by_id = {p["id"]: p for p in enriched}
        self.assertEqual(by_id[self.wp["id"]]["unread_inbox_count"], 1)
        self.assertEqual(by_id[self.bs["id"]]["unread_inbox_count"], 0)

        # Replying decrements unread count.
        updated = _bridge.reply_bridge_message(
            self.wp["id"], rec["id"], reply="Fixed in 76a94b3.", replied_by_handle="sara"
        )
        self.assertEqual(updated["status"], "replied")
        self.assertEqual(updated["reply"], "Fixed in 76a94b3.")
        self.assertIsNotNone(updated["resolved_at"])
        enriched2 = _projects.enrich_projects(_projects.load_projects_state(), [])
        by_id2 = {p["id"]: p for p in enriched2}
        self.assertEqual(by_id2[self.wp["id"]]["unread_inbox_count"], 0)

    def test_log_path_env_override_and_hermetic_guard(self):
        custom_log = self.root / "custom-audit" / "my-bridge.jsonl"
        with mock.patch.dict(os.environ, {"WOLFEPACK_BRIDGE_LOG_PATH": str(custom_log)}):
            self.assertEqual(_bridge._resolve_bridge_log_path(), custom_log)

        # Without env override and with default module global, hermetic guard uses pdir.parent.
        with mock.patch.dict(os.environ, {"WOLFEPACK_BRIDGE_LOG_PATH": ""}):
            with mock.patch.object(_bridge, "BRIDGE_LOG_PATH", _bridge._DEFAULT_BRIDGE_LOG_PATH):
                resolved = _bridge._resolve_bridge_log_path(projects_dir=self.pdir)
                self.assertEqual(resolved, self.pdir.parent / "bridge-log.jsonl")
                self.assertNotEqual(resolved.resolve(), _bridge._DEFAULT_BRIDGE_LOG_PATH.resolve())

    def test_policy_hop_limit_and_restart_safe_cooldown(self):
        # Policy off: inbox & dispatch.
        wp_no_inbox, _ = _projects.update_project(
            self.wp["id"],
            {"bridge_policy": {"allow_incoming_inbox": False, "allow_incoming_dispatch": True}},
        )
        with self.assertRaises(_bridge.BridgePolicyError) as ctx_in:
            _bridge.check_bridge_policy(wp_no_inbox, "inbox", from_project_id=self.bs["id"])
        self.assertEqual(ctx_in.exception.status_code, 403)
        self.assertEqual(ctx_in.exception.code, "bridge_inbox_disabled")

        wp_no_disp, _ = _projects.update_project(
            self.wp["id"],
            {"bridge_policy": {"allow_incoming_inbox": True, "allow_incoming_dispatch": False}},
        )
        with self.assertRaises(_bridge.BridgePolicyError) as ctx_di:
            _bridge.check_bridge_policy(wp_no_disp, "dispatch", from_project_id=self.bs["id"])
        self.assertEqual(ctx_di.exception.status_code, 403)
        self.assertEqual(ctx_di.exception.code, "bridge_dispatch_disabled")

        # Restore defaults (max_dispatch_hops=2, dispatch_cooldown_sec=30).
        wp_ok, _ = _projects.update_project(
            self.wp["id"],
            {
                "bridge_policy": {
                    "allow_incoming_inbox": True,
                    "allow_incoming_dispatch": True,
                    "max_dispatch_hops": 2,
                    "dispatch_cooldown_sec": 30,
                }
            },
        )

        # Hop limit exceeded.
        with self.assertRaises(_bridge.BridgeLimitError) as ctx_hop:
            _bridge.check_bridge_policy(wp_ok, "dispatch", from_project_id=self.bs["id"], hop_count=3)
        self.assertEqual(ctx_hop.exception.status_code, 429)
        self.assertEqual(ctx_hop.exception.code, "bridge_hop_limit_exceeded")

        # Cooldown guard: first dispatch succeeds; immediate second fails with 429 + retry_after_sec.
        t0 = time.time()
        _bridge.create_bridge_message(
            wp_ok,
            {"subject": "Urgent contract check", "body": "Blocking PR #42"},
            mode="dispatch",
            from_project_id=self.bs["id"],
            now=t0,
        )
        with self.assertRaises(_bridge.BridgeLimitError) as ctx_cd:
            _bridge.check_bridge_policy(wp_ok, "dispatch", from_project_id=self.bs["id"], now=t0 + 5)
        self.assertEqual(ctx_cd.exception.status_code, 429)
        self.assertEqual(ctx_cd.exception.code, "bridge_cooldown_active")
        self.assertGreaterEqual(ctx_cd.exception.extra["retry_after_sec"], 1)

        # Survives server restart (in-memory cooldown cache cleared -> falls back to inbox.json).
        _bridge.reset_cooldown_cache()
        with self.assertRaises(_bridge.BridgeLimitError) as ctx_cd_disk:
            _bridge.check_bridge_policy(wp_ok, "dispatch", from_project_id=self.bs["id"], now=t0 + 5)
        self.assertEqual(ctx_cd_disk.exception.code, "bridge_cooldown_active")

        # Different sender project is NOT blocked by AcmeApp's cooldown.
        _bridge.check_bridge_policy(wp_ok, "dispatch", from_project_id="proj_other", now=t0 + 5)

        # After cooldown elapses, AcmeApp can dispatch again.
        _bridge.check_bridge_policy(wp_ok, "dispatch", from_project_id=self.bs["id"], now=t0 + 35)

    def test_formatters(self):
        rec = {
            "id": "brg_abc1234567",
            "from_project_id": self.bs["id"],
            "from_project_name": "AcmeApp",
            "from_alpha_handle": "wolfe",
            "to_project_id": self.wp["id"],
            "to_project_name": "WolfePack",
            "to_alpha_handle": "sara",
            "kind": "request",
            "priority": "urgent",
            "subject": "Fix OAuth redirect",
            "body": "Need staging callback URL added.",
            "refs": ["PR#99"],
            "hop_count": 1,
            "status": "replied",
            "reply": "Added to staging.",
        }
        env = _bridge.format_dispatch_envelope(rec, max_dispatch_hops=2)
        self.assertIn("brg_abc1234567", env)
        self.assertIn(f"/api/projects/{self.wp['id']}/bridge/brg_abc1234567/reply", env)
        self.assertIn("Fix OAuth redirect", env)

        note = _bridge.format_reply_note(rec)
        self.assertIn("brg_abc1234567", note)
        self.assertIn("Added to staging.", note)
        self.assertIn("Reply", note)

        hint = _bridge.format_unread_inbox_hint(self.wp["id"], 2)
        self.assertEqual(
            hint,
            f"[Project Inbox: 2 unread cross-project memo(s) — check GET /api/projects/{self.wp['id']}/bridge/inbox]",
        )


# ---------------------------------------------------------------------------
# 2. Hermetic HTTP Endpoint Tests
# ---------------------------------------------------------------------------


class TestAlphaBridgeHTTP(_HermeticM3Mixin, unittest.TestCase):
    def setUp(self):
        self._setup_hermetic(start_http=True)
        # Same persona (`sara`) leads BOTH AcmeApp and WolfePack!
        self.bs, _ = _projects.create_project(
            {
                "name": "AcmeApp",
                "slug": "acme-app",
                "root_cwd": str(self.repo_bs),
                "lead_alpha_handle": "sara",
            }
        )
        self.wp, _ = _projects.create_project(
            {
                "name": "WolfePack",
                "slug": "wolfepack",
                "root_cwd": str(self.repo_wp),
                "lead_alpha_handle": "sara",
            }
        )
        self.gm, _ = _projects.create_project(
            {
                "name": "Gamma",
                "slug": "gamma",
                "root_cwd": str(self.repo_gm),
                "lead_alpha_handle": "wolfe",
            }
        )

        # Seed distinct live seats for Sara@AcmeApp and Sara@WolfePack.
        self.tid_sara_bs = self._seed_harness_session(
            "sara-bs-seat", cwd=self.repo_bs, role="alpha", project_id=self.bs["id"], label="Sara · AcmeApp"
        )
        self.tid_sara_wp = self._seed_harness_session(
            "sara-wp-seat", cwd=self.repo_wp, role="alpha", project_id=self.wp["id"], label="Sara · WolfePack"
        )
        self.tid_beta_bs = self._seed_harness_session(
            "beta-bs-1", cwd=self.repo_bs, role="beta", project_id=self.bs["id"]
        )
        self.tid_pup_bs = self._seed_harness_session(
            "pup-bs-1", cwd=self.repo_bs, role="pup", project_id=self.bs["id"]
        )
        self.tid_beta_wp = self._seed_harness_session(
            "beta-wp-1", cwd=self.repo_wp, role="beta", project_id=self.wp["id"]
        )

        _projects.set_project_lead_seat(self.bs["id"], lead_alpha_handle="sara", lead_thread_id=self.tid_sara_bs)
        _projects.set_project_lead_seat(self.wp["id"], lead_alpha_handle="sara", lead_thread_id=self.tid_sara_wp)

        self.hdr_sara_bs = self._auth_header(
            self.tid_sara_bs, project_id=self.bs["id"], tier="alpha", alpha_handle="sara"
        )
        self.hdr_sara_wp = self._auth_header(
            self.tid_sara_wp, project_id=self.wp["id"], tier="alpha", alpha_handle="sara"
        )
        self.hdr_beta_bs = self._auth_header(self.tid_beta_bs, project_id=self.bs["id"], tier="beta")
        self.hdr_pup_bs = self._auth_header(self.tid_pup_bs, project_id=self.bs["id"], tier="pup")

    def tearDown(self):
        self._teardown_hermetic()

    def test_inbox_memo_persists_without_waking_target_and_surfaces_unread_count(self):
        with mock.patch.object(_server, "_deliver_bridge_message_to_thread") as m_deliver, \
             mock.patch.object(_server, "_execute_launch") as m_launch:
            code, res = self._req(
                "POST",
                "/api/projects/wolfepack/bridge/inbox",
                {
                    "kind": "bug_report",
                    "priority": "normal",
                    "subject": "Mobile drawer clips on narrow screens",
                    "body": "Seen on iPhone SE viewport.",
                    "refs": ["packages/wolfeden/index.html"],
                },
                headers=self.hdr_sara_bs,
            )
            self.assertEqual(code, 201, res)
            self.assertTrue(res["ok"])
            self.assertEqual(res["unread_inbox_count"], 1)
            self.assertEqual(res["bridge"]["mode"], "inbox")
            self.assertEqual(res["bridge"]["from_project_id"], self.bs["id"])
            self.assertEqual(res["bridge"]["to_project_id"], self.wp["id"])
            # Inbox MUST NOT wake or boot target Alpha.
            m_deliver.assert_not_called()
            m_launch.assert_not_called()

        # Verify GET /api/projects shows unread_inbox_count == 1.
        code_p, proj_res = self._req("GET", "/api/projects")
        self.assertEqual(code_p, 200)
        by_id = {p["id"]: p for p in proj_res["projects"]}
        self.assertEqual(by_id[self.wp["id"]]["unread_inbox_count"], 1)

        # Target Alpha lists unread memos; cross-project Alpha is denied.
        code_in, inbox_res = self._req("GET", "/api/projects/wolfepack/bridge/inbox?status=unread", headers=self.hdr_sara_wp)
        self.assertEqual(code_in, 200, inbox_res)
        self.assertEqual(inbox_res["unread_count"], 1)
        self.assertEqual(len(inbox_res["messages"]), 1)

        code_x, x_res = self._req("GET", "/api/projects/wolfepack/bridge/inbox", headers=self.hdr_sara_bs)
        self.assertEqual(code_x, 403, x_res)
        self.assertEqual(x_res["code"], "cross_project_denied")

    def test_bridge_body_length_cap_4000(self):
        # The body cap is 4000 chars on both the store and the HTTP surface.
        self.assertEqual(_bridge.MAX_BODY_LEN, 4000)

        long_body = "x" * 3500
        cap_body = "x" * 4000
        over_body = "x" * (_bridge.MAX_BODY_LEN + 1)

        clean = _bridge.normalize_bridge_payload({"subject": "ok", "body": long_body}, mode="inbox")
        self.assertEqual(clean["body"], long_body)
        clean = _bridge.normalize_bridge_payload({"subject": "ok", "body": cap_body}, mode="dispatch")
        self.assertEqual(clean["body"], cap_body)
        with self.assertRaises(ValueError) as ctx:
            _bridge.normalize_bridge_payload({"subject": "ok", "body": over_body}, mode="inbox")
        self.assertIn("body must be 4000 characters or fewer", str(ctx.exception))

        # HTTP: a 3500-char memo is accepted (201) and stored intact.
        code, res = self._req(
            "POST",
            "/api/projects/wolfepack/bridge/inbox",
            {"subject": "Big memo", "body": long_body},
            headers=self.hdr_sara_bs,
        )
        self.assertEqual(code, 201, res)
        self.assertTrue(res["ok"])
        self.assertEqual(res["bridge"]["body"], long_body)
        code_g, g_res = self._req(
            "GET", "/api/projects/wolfepack/bridge/inbox?status=all", headers=self.hdr_sara_wp
        )
        self.assertEqual(code_g, 200, g_res)
        self.assertIn(long_body, [m["body"] for m in g_res["messages"]])

        # HTTP: 4001 chars is refused on both inbox and dispatch with the cap message.
        code_in, r_in = self._req(
            "POST",
            "/api/projects/wolfepack/bridge/inbox",
            {"subject": "Too big", "body": over_body},
            headers=self.hdr_sara_bs,
        )
        self.assertEqual(code_in, 400, r_in)
        self.assertIn("body must be 4000 characters or fewer", r_in["error"])

        code_di, r_di = self._req(
            "POST",
            "/api/projects/wolfepack/bridge/dispatch",
            {"subject": "Too big", "body": over_body},
            headers=self.hdr_sara_bs,
        )
        self.assertEqual(code_di, 400, r_di)
        self.assertIn("body must be 4000 characters or fewer", r_di["error"])

    def test_same_persona_dispatch_wakes_distinct_live_seat(self):
        delivered_calls = []

        def _fake_deliver(tid, msg, *, is_bridge_reply=False):
            delivered_calls.append((tid, msg, is_bridge_reply))
            return True, ""

        with mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver), \
             mock.patch.object(_server, "_execute_launch") as m_launch:
            # Sara@AcmeApp dispatches to Sara@WolfePack by slug.
            code, res = self._req(
                "POST",
                "/api/projects/wolfepack/bridge/dispatch",
                {
                    "kind": "question",
                    "priority": "urgent",
                    "subject": "Need bridge reply contract",
                    "body": "Confirm exact route path for replies.",
                    "refs": ["docs/specs/track1-project-packs-spec.md"],
                },
                headers=self.hdr_sara_bs,
            )
            self.assertEqual(code, 202, res)
            self.assertTrue(res["ok"])
            self.assertFalse(res["seat_booted"])
            self.assertTrue(res["delivered"])
            self.assertEqual(res["to_thread_id"], self.tid_sara_wp)
            self.assertNotEqual(res["to_thread_id"], self.tid_sara_bs)
            m_launch.assert_not_called()

        self.assertEqual(len(delivered_calls), 1)
        target_tid, env_text, is_rep = delivered_calls[0]
        self.assertEqual(target_tid, self.tid_sara_wp)
        self.assertFalse(is_rep)
        self.assertIn(res["bridge"]["id"], env_text)
        self.assertIn(f"/api/projects/{self.wp['id']}/bridge/{res['bridge']['id']}/reply", env_text)
        self.assertEqual(res["bridge"]["from_alpha_handle"], "sara")
        self.assertEqual(res["bridge"]["to_alpha_handle"], "sara")

    def test_dispatch_boots_fresh_seat_when_target_seat_missing_or_stopped(self):
        # Mark target project's seat stopped so dispatch must boot a fresh one.
        _write_json(
            self.runs_dir / "sara-wp-seat.meta.json",
            {
                "run_id": "sara-wp-seat",
                "label": "Sara · WolfePack",
                "role": "alpha",
                "model": "deepseek",
                "cwd": str(self.repo_wp),
                "permission_mode": "acceptEdits",
                "status": "stopped",
                "session_id": "11111111-1111-4111-8111-111111111111",
                "started_at": "2026-12-18T10:00:00Z",
                "updated_at": "2026-12-18T10:01:00Z",
                "project_id": self.wp["id"],
            },
        )
        launched = []

        def _fake_launch(payload, *, skip_alpha_upsert=False):
            launched.append((payload, skip_alpha_upsert))
            return 202, {"ok": True, "run_id": "fresh-wp-seat", "id": "harness:fresh-wp-seat", "model": payload["model"]}

        with mock.patch.object(_server, "_execute_launch", side_effect=_fake_launch), \
             mock.patch.object(_server, "_deliver_bridge_message_to_thread") as m_deliver:
            code, res = self._req(
                "POST",
                "/api/projects/wolfepack/bridge/dispatch",
                {
                    "kind": "request",
                    "priority": "urgent",
                    "subject": "Boot fresh seat test",
                    "body": "Wake WolfePack Lead Alpha on dead seat.",
                },
                headers=self.hdr_sara_bs,
            )
            self.assertEqual(code, 202, res)
            self.assertTrue(res["seat_booted"])
            self.assertTrue(res["delivered"])
            self.assertEqual(res["to_thread_id"], "harness:fresh-wp-seat")
            # Boot prompt already carries the envelope — no duplicate second delivery!
            m_deliver.assert_not_called()

        self.assertEqual(len(launched), 1)
        boot_payload, skip_upsert = launched[0]
        self.assertTrue(skip_upsert)
        self.assertEqual(boot_payload["cwd"], str(self.repo_wp))
        self.assertEqual(boot_payload["project_id"], self.wp["id"])
        self.assertIn(res["bridge"]["id"], boot_payload["prompt"])
        self.assertIn("Boot fresh seat test", boot_payload["prompt"])

        # Lead seat updated on project and persisted in inbox + bridge-log.
        wp_after = _projects.get_project(self.wp["id"])
        self.assertEqual(wp_after["lead_thread_id"], "harness:fresh-wp-seat")
        self.assertEqual(res["bridge"]["to_thread_id"], "harness:fresh-wp-seat")
        log_entries = _bridge.list_bridge_log(limit=10)
        self.assertEqual(log_entries[0]["to_thread_id"], "harness:fresh-wp-seat")
        self.assertEqual(log_entries[0]["id"], res["bridge"]["id"])

    def test_hop_limit_cooldown_and_policy_disabled_over_http(self):
        with mock.patch.object(_server, "_deliver_bridge_message_to_thread", return_value=(True, "")) as m_del, \
             mock.patch.object(_server, "_execute_launch") as m_launch:
            # 1. Hop limit exceeded -> 429 bridge_hop_limit_exceeded, zero delivery/boot.
            c_hop, r_hop = self._req(
                "POST",
                "/api/projects/wolfepack/bridge/dispatch",
                {"subject": "Too many hops", "body": "Loop test", "hop_count": 3},
                headers=self.hdr_sara_bs,
            )
            self.assertEqual(c_hop, 429, r_hop)
            self.assertEqual(r_hop["code"], "bridge_hop_limit_exceeded")
            m_del.assert_not_called()
            m_launch.assert_not_called()

            # 2. First valid dispatch succeeds -> immediate second hits 429 bridge_cooldown_active.
            c_ok, r_ok = self._req(
                "POST",
                "/api/projects/wolfepack/bridge/dispatch",
                {"subject": "First dispatch", "body": "Initial ping"},
                headers=self.hdr_sara_bs,
            )
            self.assertEqual(c_ok, 202, r_ok)
            self.assertEqual(m_del.call_count, 1)

            c_cd, r_cd = self._req(
                "POST",
                "/api/projects/wolfepack/bridge/dispatch",
                {"subject": "Rapid second dispatch", "body": "Should be throttled"},
                headers=self.hdr_sara_bs,
            )
            self.assertEqual(c_cd, 429, r_cd)
            self.assertEqual(r_cd["code"], "bridge_cooldown_active")
            self.assertGreaterEqual(r_cd["retry_after_sec"], 1)
            self.assertEqual(m_del.call_count, 1)

            # 3. Policy disabled -> 403, zero delivery/boot.
            _projects.update_project(
                self.wp["id"],
                {"bridge_policy": {"allow_incoming_inbox": False, "allow_incoming_dispatch": False}},
            )
            c_in_off, r_in_off = self._req(
                "POST",
                "/api/projects/wolfepack/bridge/inbox",
                {"subject": "Blocked memo", "body": "Inbox off"},
                headers=self.hdr_sara_bs,
            )
            self.assertEqual(c_in_off, 403, r_in_off)
            self.assertEqual(r_in_off["code"], "bridge_inbox_disabled")

            c_di_off, r_di_off = self._req(
                "POST",
                "/api/projects/wolfepack/bridge/dispatch",
                {"subject": "Blocked dispatch", "body": "Dispatch off"},
                headers=self.hdr_sara_bs,
            )
            self.assertEqual(c_di_off, 403, r_di_off)
            self.assertEqual(r_di_off["code"], "bridge_dispatch_disabled")
            self.assertEqual(m_del.call_count, 1)

    def test_reply_routes_back_to_sender_and_ack_does_not_wake(self):
        # Drop two memos from AcmeApp -> WolfePack.
        _, m1 = self._req(
            "POST",
            "/api/projects/wolfepack/bridge/inbox",
            {"subject": "Memo 1", "body": "Needs a reply"},
            headers=self.hdr_sara_bs,
        )
        _, m2 = self._req(
            "POST",
            "/api/projects/wolfepack/bridge/inbox",
            {"subject": "Memo 2", "body": "FYI only"},
            headers=self.hdr_sara_bs,
        )
        bid1 = m1["bridge"]["id"]
        bid2 = m2["bridge"]["id"]

        # Cross-project Alpha cannot reply to WolfePack's memo.
        c_x, r_x = self._req(
            "POST",
            f"/api/projects/wolfepack/bridge/{bid1}/reply",
            {"reply": "Snooping"},
            headers=self.hdr_sara_bs,
        )
        self.assertEqual(c_x, 403, r_x)
        self.assertEqual(r_x["code"], "cross_project_denied")

        # WolfePack Alpha replies with text -> delivers compact terminal reply note back to sender thread.
        delivered = []

        def _fake_deliver(tid, msg, *, is_bridge_reply=False):
            delivered.append((tid, msg, is_bridge_reply))
            return True, ""

        with mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver):
            c_rep, r_rep = self._req(
                "POST",
                f"/api/projects/wolfepack/bridge/{bid1}/reply",
                {"reply": "Fixed and pushed on main."},
                headers=self.hdr_sara_wp,
            )
            self.assertEqual(c_rep, 200, r_rep)
            self.assertTrue(r_rep["reply_delivered"])
            self.assertEqual(r_rep["bridge"]["status"], "replied")
            self.assertEqual(r_rep["unread_inbox_count"], 1)

            self.assertEqual(len(delivered), 1)
            self.assertEqual(delivered[0][0], self.tid_sara_bs)
            self.assertTrue(delivered[0][2])  # is_bridge_reply=True
            self.assertIn("Fixed and pushed on main.", delivered[0][1])

            # Re-acknowledging or dismissing an ALREADY-REPLIED memo must NOT re-wake sender!
            c_reack, r_reack = self._req(
                "POST",
                f"/api/projects/wolfepack/bridge/{bid1}/reply",
                {"status": "dismissed"},
                headers=self.hdr_sara_wp,
            )
            self.assertEqual(c_reack, 200, r_reack)
            self.assertFalse(r_reack["reply_delivered"])
            self.assertEqual(r_reack["bridge"]["status"], "dismissed")
            self.assertEqual(len(delivered), 1)

            # Acknowledge Memo 2 without reply text -> does NOT wake sender.
            c_ack, r_ack = self._req(
                "POST",
                f"/api/projects/wolfepack/bridge/{bid2}/reply",
                {"status": "acknowledged"},
                headers=self.hdr_sara_wp,
            )
            self.assertEqual(c_ack, 200, r_ack)
            self.assertFalse(r_ack["reply_delivered"])
            self.assertEqual(r_ack["bridge"]["status"], "acknowledged")
            self.assertEqual(r_ack["unread_inbox_count"], 0)
            self.assertEqual(len(delivered), 1)

        # `?status=unread` is now empty; `?status=all` returns both.
        _, u_res = self._req("GET", "/api/projects/wolfepack/bridge/inbox?status=unread", headers=self.hdr_sara_wp)
        self.assertEqual(u_res["messages"], [])
        _, a_res = self._req("GET", "/api/projects/wolfepack/bridge/inbox?status=all", headers=self.hdr_sara_wp)
        self.assertEqual(len(a_res["messages"]), 2)

    def test_unauthenticated_thread_header_spoofing_and_self_or_orphan_dispatch_rejected(self):
        # Spoofing a Lead Alpha's thread ID via X-WolfeDen-Thread-Id without a Bearer token
        # MUST be rejected with 401 across all 5 bridge endpoints. H9 note: the central
        # mutation-auth wall now refuses POSTs first (code "human_auth_required") before
        # the bridge handler runs, while GETs still reach the bridge handler's own auth
        # (code "bridge_auth_required"). Every spoof is still refused with 401; only the
        # refusing wall's code differs per verb.
        spoof_hdr = {"X-WolfeDen-Thread-Id": self.tid_sara_bs}
        for method, path, body, expected_code in (
            ("POST", "/api/projects/wolfepack/bridge/inbox", {"subject": "s", "body": "b"}, "human_auth_required"),
            ("POST", "/api/projects/wolfepack/bridge/dispatch", {"subject": "s", "body": "b"}, "human_auth_required"),
            ("GET", "/api/projects/acme-app/bridge/inbox", None, "bridge_auth_required"),
            ("POST", "/api/projects/acme-app/bridge/brg_1234567890/reply", {"status": "acknowledged"}, "human_auth_required"),
            ("GET", "/api/bridge/log", None, "bridge_auth_required"),
        ):
            code, res = self._req(method, path, body, headers=spoof_hdr)
            self.assertEqual(code, 401, f"Expected 401 for unauthenticated header on {method} {path}: {res}")
            self.assertEqual(res.get("code"), expected_code)

        # Self-dispatch (AcmeApp -> AcmeApp) is rejected with 400.
        c_self, r_self = self._req(
            "POST",
            "/api/projects/acme-app/bridge/dispatch",
            {"subject": "Self ping", "body": "Should fail"},
            headers=self.hdr_sara_bs,
        )
        self.assertEqual(c_self, 400, r_self)

        # Orphan Alpha (authenticated token with no assigned project) cannot dispatch.
        orphan_hdr = self._auth_header("harness:orphan-alpha", project_id="", tier="alpha", alpha_handle="sara")
        c_orph, r_orph = self._req(
            "POST",
            "/api/projects/wolfepack/bridge/dispatch",
            {"subject": "Orphan ping", "body": "No project"},
            headers=orphan_hdr,
        )
        self.assertEqual(c_orph, 403, r_orph)
        self.assertEqual(r_orph.get("code"), "cross_project_denied")

    def test_boot_dispatch_persists_record_even_if_cooldown_races_mid_boot(self):
        # Simulate a stopped seat where a concurrent dispatch sets cooldown while boot is in flight:
        # because the boot already delivered the envelope, create_bridge_message(policy_checked=True)
        # MUST still persist the record so no un-audited wake or orphan reply target is created.
        _write_json(
            self.runs_dir / "sara-wp-seat.meta.json",
            {
                "run_id": "sara-wp-seat",
                "label": "Sara · WolfePack",
                "role": "alpha",
                "model": "deepseek",
                "cwd": str(self.repo_wp),
                "permission_mode": "acceptEdits",
                "status": "stopped",
                "session_id": "11111111-1111-4111-8111-111111111111",
                "started_at": "2026-12-18T10:00:00Z",
                "updated_at": "2026-12-18T10:01:00Z",
                "project_id": self.wp["id"],
            },
        )

        def _racy_launch(payload, *, skip_alpha_upsert=False):
            # Another dispatch from the same sender lands right in the middle of booting!
            _bridge.create_bridge_message(
                self.wp,
                {"subject": "Racy concurrent dispatch", "body": "Sets cooldown"},
                mode="dispatch",
                from_project_id=self.bs["id"],
            )
            return 202, {"ok": True, "run_id": "boot-racy-seat", "id": "harness:boot-racy-seat", "model": payload["model"]}

        with mock.patch.object(_server, "_execute_launch", side_effect=_racy_launch):
            code, res = self._req(
                "POST",
                "/api/projects/wolfepack/bridge/dispatch",
                {"subject": "Boot race test", "body": "Must persist despite mid-boot cooldown"},
                headers=self.hdr_sara_bs,
            )
            self.assertEqual(code, 202, res)
            self.assertTrue(res["seat_booted"])
            stored = _bridge.get_bridge_message(self.wp["id"], res["bridge"]["id"])
            self.assertIsNotNone(stored)
            self.assertEqual(stored["to_thread_id"], "harness:boot-racy-seat")

    def test_beta_and_pup_403_and_audit_log_scoping(self):
        # Seed one AcmeApp->WolfePack memo and one Human->Gamma memo.
        _, m_bs = self._req(
            "POST",
            "/api/projects/wolfepack/bridge/inbox",
            {"subject": "BS to WP", "body": "Hello WP"},
            headers=self.hdr_sara_bs,
        )
        self._req(
            "POST",
            "/api/projects/gamma/bridge/inbox",
            {"subject": "Human to Gamma", "body": "Private Gamma memo"},
        )
        bid = m_bs["bridge"]["id"]

        # Beta and Pup get 403 alpha_only on EVERY bridge endpoint.
        for hdr in (self.hdr_beta_bs, self.hdr_pup_bs):
            for method, path, body in (
                ("POST", "/api/projects/wolfepack/bridge/inbox", {"subject": "x", "body": "y"}),
                ("POST", "/api/projects/wolfepack/bridge/dispatch", {"subject": "x", "body": "y"}),
                ("GET", "/api/projects/acme-app/bridge/inbox", None),
                ("POST", f"/api/projects/wolfepack/bridge/{bid}/reply", {"status": "acknowledged"}),
                ("GET", "/api/bridge/log", None),
            ):
                code, res = self._req(method, path, body, headers=hdr)
                self.assertEqual(code, 403, f"Expected 403 for {method} {path}: {res}")
                self.assertEqual(res.get("code"), "alpha_only")

        # Audit log scoping: Human sees all (2), AcmeApp Alpha sees only BS<->WP (1, Gamma hidden).
        c_h, r_h = self._req("GET", "/api/bridge/log?limit=50")
        self.assertEqual(c_h, 200)
        self.assertEqual(r_h["count"], 2)

        c_a, r_a = self._req("GET", "/api/bridge/log?limit=50", headers=self.hdr_sara_bs)
        self.assertEqual(c_a, 200)
        self.assertEqual(r_a["count"], 1)
        self.assertEqual(r_a["entries"][0]["subject"], "BS to WP")

    def test_next_turn_unread_inbox_hint_in_post_reply(self):
        sent_prompts = []

        def _fake_warm_send(**kwargs):
            sent_prompts.append(kwargs.get("prompt_text", ""))

        # wp-4y0.58 fixture drift: _post_reply now runs a routing preflight
        # (resolve_execution_route) before delivering the reply, which would hit
        # the live CCR gateway / model fallbacks. Stub it hermetically (same
        # shape as tests/test_den_lead.py's fixture) so this test only exercises
        # the unread-inbox hint enrichment.
        def _fake_route(model, routing_policy=None, **kwargs):
            return {
                "effective_model": model,
                "resolved_route": model,
                "transport": "openrouter_ccr",
                "billing_source": "test",
                "billing_label": "test",
                "fallback_level": 0,
                "blocked": False,
                "requires_confirmation": False,
            }

        with mock.patch.object(_server._WARM_POOL, "send_message", side_effect=_fake_warm_send), \
             mock.patch.object(_providers, "resolve_execution_route", side_effect=_fake_route):
            # 1. When unread == 0 -> NO hint prepended to Lead Alpha reply.
            c0, r0 = self._req(
                "POST",
                f"/api/sessions/{urllib.parse.quote(self.tid_sara_wp, safe='')}/reply",
                {"message": "Morning status check"},
            )
            self.assertEqual(c0, 202, r0)
            self.assertEqual(len(sent_prompts), 1)
            self.assertNotIn("[Project Inbox:", sent_prompts[-1])
            self.assertEqual(sent_prompts[-1], "Morning status check")

            # 2. Drop 2 unread memos into WolfePack.
            self._req(
                "POST",
                "/api/projects/wolfepack/bridge/inbox",
                {"subject": "Memo A", "body": "Details A"},
                headers=self.hdr_sara_bs,
            )
            self._req(
                "POST",
                "/api/projects/wolfepack/bridge/inbox",
                {"subject": "Memo B", "body": "Details B"},
                headers=self.hdr_sara_bs,
            )

            # 3. Lead Alpha receives normal reply -> 1-line unread hint prepended!
            c1, r1 = self._req(
                "POST",
                f"/api/sessions/{urllib.parse.quote(self.tid_sara_wp, safe='')}/reply",
                {"message": "Continue milestone"},
            )
            self.assertEqual(c1, 202, r1)
            expected_hint = _bridge.format_unread_inbox_hint(self.wp["id"], 2)
            self.assertTrue(sent_prompts[-1].startswith(expected_hint + "\n\nContinue milestone"), sent_prompts[-1])

            # 4. Beta in WolfePack receives normal reply while unread == 2 -> NO hint prepended!
            c2, r2 = self._req(
                "POST",
                f"/api/sessions/{urllib.parse.quote(self.tid_beta_wp, safe='')}/reply",
                {"message": "Run tests"},
            )
            self.assertEqual(c2, 202, r2)
            self.assertNotIn("[Project Inbox:", sent_prompts[-1])

    def test_demo_mode_guards(self):
        with mock.patch.object(_server, "DEMO_MODE", True):
            for path, body in (
                ("/api/projects/wolfepack/bridge/inbox", {"subject": "x", "body": "y"}),
                ("/api/projects/wolfepack/bridge/dispatch", {"subject": "x", "body": "y"}),
                ("/api/projects/wolfepack/bridge/brg_1234567890/reply", {"status": "acknowledged"}),
            ):
                code, res = self._req("POST", path, body)
                self.assertEqual(code, 403, f"Expected 403 in DEMO_MODE for {path}: {res}")

            c_in, _ = self._req("GET", "/api/projects/wolfepack/bridge/inbox")
            self.assertEqual(c_in, 404)

            c_log, r_log = self._req("GET", "/api/bridge/log")
            self.assertEqual(c_log, 200)
            self.assertEqual(r_log["entries"], [])


# ---------------------------------------------------------------------------
# 3. Cross-Provider Skill Validation (`skills/project-bridge/SKILL.md`)
# ---------------------------------------------------------------------------


class TestProjectBridgeSkill(unittest.TestCase):
    def test_skill_frontmatter_encoding_and_dry_run_sync(self):
        skill_dir = ROOT / "skills" / "project-bridge"
        skill_md = skill_dir / "SKILL.md"
        self.assertTrue(skill_md.is_file(), "skills/project-bridge/SKILL.md must exist")

        raw = skill_md.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "SKILL.md must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", raw, "SKILL.md must use LF line endings")

        sync_mod = _load_sync_skills()
        errs = sync_mod.validate_skill_dir(skill_dir)
        self.assertEqual(errs, [], f"Skill validation errors: {errs}")

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            tmp = pathlib.Path(td)
            claude_home = tmp / "claude"
            gemini_cfg = tmp / "gemini"
            codex_home = tmp / "codex"
            codex_home.mkdir()

            rep = sync_mod.sync_skills(
                repo_dir=ROOT,
                claude_home=claude_home,
                gemini_config=gemini_cfg,
                codex_home=codex_home,
                dry_run=True,
            )
            self.assertTrue(rep["ok"], rep)
            self.assertIn("project-bridge", rep.get("skills", []))
            # Dry run must not write anything to disk.
            self.assertFalse((claude_home / "skills").exists())
            self.assertFalse((gemini_cfg / "plugins").exists())
            self.assertFalse((codex_home / "skills").exists())

        text = raw.decode("utf-8")
        for expected in (
            "name: project-bridge",
            "alpha_only",
            "@",
            "#",
            "/api/projects/directory",
            "/bridge/inbox",
            "/bridge/dispatch",
            "/reply",
            "stack-proposal",
            "/approvals",
            "allow_for_project",
            "WOLFEDEN_THREAD_TOKEN",
        ):
            self.assertIn(expected, text, f"Expected '{expected}' in skills/project-bridge/SKILL.md")


if __name__ == "__main__":
    unittest.main()
