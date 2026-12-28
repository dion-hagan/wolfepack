"""Hermetic regression tests for Den Lead cross-project permission rules (wp-4y0.56).

Covers the four 403 surfaces and the Gate0 parity gap reported against the Den Lead
(Meta-Alpha) seat:

1. Den Lead Bearer token -> POST /api/projects/<pid>/permissions/rules returns 201 on
   a non-human_only project (including a project the Den Lead is not bound to).
2. /clear shift rotation rebinds den-lead.json AND syncs runtime tokens, so the
   rotated successor leaf keeps working (201) while the pre-rotation token fails
   closed (403 cross_project_denied).
3. When den-lead.json still points at a rotated ancestor (config update raced or
   failed), the live successor leaf's token still resolves tier='den_lead' through
   the rotated_to chain, while unbound / rebound / unrelated stale tokens keep
   failing closed (the wp-4y0.56 security invariant).
4. human_only projects still return 403 human_approval_required for Den Lead.
5. can_solve_alpha_permissions=False still returns
   403 den_lead_permission_solver_disabled.
6. Gate0 control-plane allow-list: caller_role='den_lead' with no bound project may
   POST its Rule #6 Tier-2 routes (permission rules, approvals, staffing, seat ops,
   channel sync/archive); an unbound Project Alpha stays strictly fail-closed on
   them, beads stay bound-only, and admin/DELETE routes stay Tier 3 for everyone.

The HTTP fixture mirrors tests/test_den_lead.py's _HermeticDenLeadMixin (repo
convention: copy the fixture, never import it). Everything runs inside
tests._isolation.install_test_sandbox() -- no live ~/.wolfepack or ~/.claude state.
"""

import http.client
import json
import os
import pathlib
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT / "packages" / "wolfeden") not in sys.path:
    sys.path.insert(0, str(ROOT / "packages" / "wolfeden"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import bridge as _bridge  # noqa: E402
import council as _council
import permissions as _permissions
import projects as _projects
import providers as _providers
import server as _server  # noqa: E402


BLANKET_NON_GET_4100_REASON = (
    "non-GET HTTP call to localhost WolfeDen (:4100) requires human approval"
)


class _HermeticDenLeadFixture:
    """Isolated temp WolfeDen HTTP server with stubbed launches and sessions.

    Trimmed mirror of tests/test_den_lead.py's _HermeticDenLeadMixin: same temp
    paths, same patches, same _req/_auth/_seed_harness helpers.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="den-lead-perm-rules-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.projects_path = self.tmp / "wolfeden-projects.json"
        self.projects_dir = self.tmp / "projects"
        self.den_lead_path = self.tmp / "den-lead.json"
        self.bridge_log_path = self.tmp / "bridge-log.jsonl"
        self.tokens_path = self.tmp / "runtime-tokens.json"
        self.config_path = self.tmp / "wolfeden.json"
        self.alphas_path = self.tmp / "wolfeden-alphas.json"
        self.profiles_path = self.tmp / "wolfeden-profiles.json"
        self.runs_dir = self.tmp / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.repo_a = self.tmp / "repo-alpha"
        self.repo_b = self.tmp / "repo-beta"
        for d in (self.repo_a, self.repo_b):
            d.mkdir(parents=True, exist_ok=True)
        (self.repo_a / ".git").mkdir()

        self.config_path.write_text(
            json.dumps({
                "default_cwd": str(self.repo_a),
                "warm_sessions_enabled": False,
                "auto_rotate_enabled": True,
                "auto_rotate_max_compactions": 2,
                "archived_ids": [],
                "pinned_ids": [],
                "auto_archive_pups": False,
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        self.alphas_path.write_text(
            json.dumps({
                "alphas": [
                    {"handle": "sara", "name": "Sara", "model": "claude-opus", "pack_id": "claude"},
                    {"handle": "torin", "name": "Torin", "model": "antigravity-pro", "pack_id": "neon"},
                    {"handle": "wolfe", "name": "Wolfe", "model": "claude-opus", "pack_id": "claude"},
                ]
            }, indent=2) + "\n",
            encoding="utf-8",
        )

        self._saved = {
            "PROJECTS_PATH": _projects.PROJECTS_PATH,
            "PROJECTS_DIR": _projects.PROJECTS_DIR,
            "DEN_LEAD_PATH": _projects.DEN_LEAD_PATH,
            "BRIDGE_LOG_PATH": _bridge.BRIDGE_LOG_PATH,
            "RUNTIME_TOKENS_PATH": _server.RUNTIME_TOKENS_PATH,
            "WOLFEDEN_CONFIG_PATH": _server.WOLFEDEN_CONFIG_PATH,
            "RUNS_DIR": _server.RUNS_DIR,
            "ALPHAS_PATH": _council.ALPHAS_PATH,
            "PROFILES_PATH": _providers.PROFILES_PATH,
            "DEMO_MODE": _server.DEMO_MODE,
        }
        _projects.PROJECTS_PATH = self.projects_path
        _projects.PROJECTS_DIR = self.projects_dir
        _projects.DEN_LEAD_PATH = self.den_lead_path
        _bridge.BRIDGE_LOG_PATH = self.bridge_log_path
        _server.RUNTIME_TOKENS_PATH = self.tokens_path
        _server.WOLFEDEN_CONFIG_PATH = self.config_path
        _server.RUNS_DIR = self.runs_dir
        _council.ALPHAS_PATH = self.alphas_path
        _providers.PROFILES_PATH = self.profiles_path
        _server.DEMO_MODE = False
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()

        self._env_backup = {
            k: os.environ.pop(k, None)
            for k in (
                "WOLFEPACK_PROJECTS_DIR",
                "WOLFEPACK_DEN_LEAD_PATH",
                "WOLFEPACK_BRIDGE_LOG_PATH",
                "WOLFEPACK_RUNTIME_TOKENS_PATH",
            )
        }

        self.launched_workers = []

        def _fake_launch_worker(model, cwd, mode, run_id, label, task_file, **kwargs):
            self.launched_workers.append({"model": model, "cwd": cwd, "run_id": run_id})
            meta_p = self.runs_dir / f"{run_id}.meta.json"
            if not meta_p.exists():
                meta_p.write_text(
                    json.dumps({
                        "run_id": run_id,
                        "label": label or run_id,
                        "role": kwargs.get("role") or "pup",
                        "model": model,
                        "cwd": cwd,
                        "permission_mode": mode,
                        "status": "done",
                        "started_at": "2026-12-19T00:00:00Z",
                        "updated_at": "2026-12-19T00:00:01Z",
                    }, indent=2) + "\n",
                    encoding="utf-8",
                )
            proc = mock.MagicMock()
            proc.pid = 42424
            return proc

        self._patches = [
            mock.patch.object(_server, "_launch_worker", side_effect=_fake_launch_worker),
            mock.patch.object(_server, "_deliver_bridge_message_to_thread", return_value=(True, "")),
            mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None),
            mock.patch.object(_server, "_find_claude_exe", return_value=None),
            mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
            mock.patch.object(_server._WARM_POOL, "get_worker", return_value=None),
            mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False),
            mock.patch.object(_server._WARM_POOL, "stop", return_value=None),
            mock.patch.object(
                _providers,
                "resolve_execution_route",
                side_effect=lambda model, routing_policy=None: {
                    "effective_model": model,
                    "resolved_route": model,
                    "transport": "openrouter_ccr",
                    "billing_source": "test",
                    "billing_label": "test",
                    "fallback_level": 0,
                    "blocked": False,
                    "requires_confirmation": False,
                },
            ),
        ]
        for p in self._patches:
            p.start()

        self.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=3)
        for p in reversed(self._patches):
            p.stop()
        with _server._APPROVALS._lock:
            _server._APPROVALS._by_session.clear()
            _server._APPROVALS._in_flight.clear()
        for k, v in self._saved.items():
            if k in ("PROJECTS_PATH", "PROJECTS_DIR", "DEN_LEAD_PATH"):
                setattr(_projects, k, v)
            elif k == "BRIDGE_LOG_PATH":
                _bridge.BRIDGE_LOG_PATH = v
            elif k == "ALPHAS_PATH":
                _council.ALPHAS_PATH = v
            elif k == "PROFILES_PATH":
                _providers.PROFILES_PATH = v
            else:
                setattr(_server, k, v)
        for k, v in self._env_backup.items():
            if v is not None:
                os.environ[k] = v
        _server._reset_runtime_tokens_cache()
        _bridge.reset_cooldown_cache()
        self._tmp.cleanup()

    def _req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        if headers is None:
            # headers=None models a Human/CEO browser request; agents pass explicit headers.
            hdrs = {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}
        else:
            hdrs = dict(headers)
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read().decode("utf-8", errors="replace")
        conn.close()
        try:
            parsed = json.loads(data) if data else {}
        except ValueError:
            parsed = {"_raw": data}
        return resp.status, parsed

    def _auth(self, token):
        return {"Authorization": f"Bearer {token}"}

    def _seed_harness(self, run_id, *, role="pup", status="done", cwd=None, project_id="", label="", compaction_count=0, parent_id=""):
        meta = {
            "run_id": run_id,
            "label": label or run_id,
            "role": role,
            "model": "deepseek",
            "cwd": str(cwd or self.repo_a),
            "permission_mode": "acceptEdits",
            "status": status,
            "pid": None,
            "started_at": "2026-12-19T00:00:00Z",
            "updated_at": "2026-12-19T00:01:00Z",
            "finished_at": "2026-12-19T00:01:00Z" if status != "running" else None,
            "compaction_count": compaction_count,
            "session_id": "11111111-1111-4111-8111-111111111111",
        }
        if project_id:
            meta["project_id"] = project_id
        if parent_id:
            meta["parent_id"] = str(parent_id)
        (self.runs_dir / f"{run_id}.meta.json").write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf-8"
        )
        (self.runs_dir / f"{run_id}.events.jsonl").write_text(
            json.dumps({"type": "user", "text": "hello", "timestamp": "2026-12-19T00:00:00Z"}) + "\n",
            encoding="utf-8",
        )
        tid = f"harness:{run_id}"
        if project_id:
            _projects.assign_thread_project(tid, project_id)
        return tid


class TestDenLeadPermissionsRulesHTTP(_HermeticDenLeadFixture, unittest.TestCase):
    """Scenarios 1-5: the Den Lead HTTP surface for cross-project permission rules."""

    def setUp(self):
        super().setUp()
        self.proj_a, _ = _projects.create_project({
            "name": "WolfePack",
            "slug": "wolfepack",
            "root_cwd": str(self.repo_a),
            "lead_alpha_handle": "torin",
        })
        self.proj_b, _ = _projects.create_project({
            "name": "AcmeApp",
            "slug": "acme-app",
            "root_cwd": str(self.repo_b),
            "lead_alpha_handle": "wolfe",
        })
        self.den_run_id = "den-perm-shift"
        self.den_tid = self._seed_harness(self.den_run_id, role="den_lead", status="done", cwd=self.repo_a)
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": self.den_tid})
        self.tok_den = _server._issue_thread_token(self.den_tid, project_id="", tier="den_lead", alpha_handle="sara")

    def _post_rule(self, proj_id, rule, token):
        return self._req(
            "POST",
            f"/api/projects/{proj_id}/permissions/rules",
            {"rule": rule},
            headers=self._auth(token),
        )

    def test_den_lead_bearer_post_permissions_rules_201(self):
        # Scenario 1: the exact reported 403 cross_project_denied repro.
        st, body = self._post_rule(self.proj_a["id"], "Bash(python -m unittest:*)", self.tok_den)
        self.assertEqual(st, 201, body)
        # Cross-project: the Den Lead is bound to no single project by design.
        st, body = self._post_rule(self.proj_b["id"], "Bash(go test:*)", self.tok_den)
        self.assertEqual(st, 201, body)
        # The audit trail records the den_lead actor on both projects.
        for pid in (self.proj_a["id"], self.proj_b["id"]):
            perms = _permissions.load_project_permissions(pid, projects_dir=self.projects_dir)
            self.assertTrue(
                any(r["added_by_tier"] == "den_lead" and r["added_by_handle"] == "sara" for r in perms["rules"]),
                (pid, perms["rules"]),
            )

    def test_clear_rotation_rebinds_den_lead_and_old_token_fails_closed(self):
        # Scenario 2: /clear on the Den Lead seat rotates the shift; den-lead.json
        # and the runtime tokens must move together.
        encoded = self.den_tid.replace(":", "%3A")
        st, body = self._req(
            "POST",
            f"/api/sessions/{encoded}/clear",
            {"mode": "", "note": "Fresh shift"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body.get("mode"), "rotate", body)
        new_tid = str(body.get("new_id") or "")
        self.assertTrue(new_tid, body)
        self.assertNotEqual(new_tid, self.den_tid)

        dl = _projects.load_den_lead()
        self.assertEqual(str(dl.get("thread_id") or ""), new_tid)

        # The rotated successor leaf carries a fresh tier='den_lead' token and can
        # add permission rules cross-project.
        env_new = _server._thread_env(new_tid)
        tok_new = str(env_new.get("WOLFEDEN_THREAD_TOKEN") or "")
        self.assertTrue(tok_new)
        caller_new = _server._resolve_caller_from_headers({"Authorization": f"Bearer {tok_new}"})
        self.assertEqual(caller_new["tier"], "den_lead")
        self.assertEqual(caller_new["thread_id"], new_tid)
        self.assertEqual(caller_new["scope"], "den")
        st, body = self._post_rule(self.proj_a["id"], "Bash(python -m unittest:*)", tok_new)
        self.assertEqual(st, 201, body)

        # The pre-rotation token was demoted: it fails closed with the exact
        # cross_project_denied code from the bug report.
        caller_old = _server._resolve_caller_from_headers({"Authorization": f"Bearer {self.tok_den}"})
        self.assertNotEqual(caller_old["tier"], "den_lead")
        st, body = self._post_rule(self.proj_a["id"], "Bash(old-token:*)", self.tok_den)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied", body)

    def test_stale_ancestor_config_resolves_live_leaf_and_stale_tokens_fail_closed(self):
        # Scenario 3: den-lead.json still points at a rotated ancestor (the config
        # update raced or failed). The live leaf's token must keep resolving as
        # Den Lead through the rotated_to chain; everything else fails closed.
        res = _server._rotate_harness_thread(self.den_run_id, reason="compaction_limit", trigger_recall=False)
        self.assertTrue(res.get("ok") and res.get("rotated"), res)
        leaf_tid = str(res.get("new_id") or "")
        self.assertNotEqual(leaf_tid, self.den_tid)
        env_leaf = _server._thread_env(leaf_tid)
        tok_leaf = str(env_leaf.get("WOLFEDEN_THREAD_TOKEN") or "")
        self.assertTrue(tok_leaf)

        # Simulate the stranding race: the rebind never landed, so the config
        # still names the rotated ancestor.
        _projects.update_den_lead({"thread_id": self.den_tid})

        caller = _server._resolve_caller_from_headers({"Authorization": f"Bearer {tok_leaf}"})
        self.assertEqual(caller["tier"], "den_lead")
        self.assertEqual(caller["thread_id"], leaf_tid)
        self.assertEqual(caller["scope"], "den")
        # ... and the leaf keeps its cross-project permission-rule surface.
        st, body = self._post_rule(self.proj_a["id"], "Bash(python -m unittest:*)", tok_leaf)
        self.assertEqual(st, 201, body)

        # Invariant: unbind the seat -> the leaf token fails closed.
        _projects.update_den_lead({"thread_id": ""})
        caller_unbound = _server._resolve_caller_from_headers({"Authorization": f"Bearer {tok_leaf}"})
        self.assertNotEqual(caller_unbound["tier"], "den_lead")

        # Invariant: rebind to a different thread -> leaf AND ancestor tokens fail closed.
        other_tid = self._seed_harness("den-rebound", role="alpha", status="done", cwd=self.repo_a)
        _projects.update_den_lead({"thread_id": other_tid})
        for stale_tok in (tok_leaf, self.tok_den):
            caller_stale = _server._resolve_caller_from_headers({"Authorization": f"Bearer {stale_tok}"})
            self.assertNotEqual(caller_stale["tier"], "den_lead")
            st, body = self._post_rule(self.proj_a["id"], "Bash(stale:*)", stale_tok)
            self.assertEqual(st, 403, body)
            # Fail-closed denial: the demoted record's tier decides which wall
            # catches it (alpha pid '' -> cross_project_denied; demoted-to-pup ->
            # pup_approval_denied). Either way the stale token gets no rules.
            self.assertIn(body.get("code"), ("cross_project_denied", "pup_approval_denied"), body)

        # Invariant: an unrelated stale den_lead token (not in any chain from the
        # bound seat) fails closed too.
        stale_tid = self._seed_harness("den-stale-9", role="den_lead", status="done", cwd=self.repo_a)
        tok_stale = _server._issue_thread_token(stale_tid, project_id="", tier="den_lead", alpha_handle="sara")
        caller_stale9 = _server._resolve_caller_from_headers({"Authorization": f"Bearer {tok_stale}"})
        self.assertNotEqual(caller_stale9["tier"], "den_lead")

    def test_sync_demotes_full_rotation_chain_after_rebind(self):
        # Reviewer polish S1 (wp-4y0.56): a multi-hop chain A->B->C on disk. When
        # the configured ANCESTOR seat is rebound to an unrelated thread X, every
        # intermediate seat's token must lose Den Lead at the store level, not
        # just old_tid's record.
        tid_a = self._seed_harness("den-s1-a", role="den_lead", status="done", cwd=self.repo_a)
        tid_b = self._seed_harness("den-s1-b", role="den_lead", status="done", cwd=self.repo_a)
        tid_c = self._seed_harness("den-s1-c", role="den_lead", status="done", cwd=self.repo_a)
        for src_run, dst_tid in (("den-s1-a", tid_b), ("den-s1-b", tid_c)):
            meta_path = self.runs_dir / f"{src_run}.meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            meta["rotated_to"] = dst_tid
            meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        _projects.update_den_lead({"thread_id": tid_a})
        tok_a = _server._issue_thread_token(tid_a, project_id="", tier="den_lead", alpha_handle="sara")
        tok_b = _server._issue_thread_token(tid_b, project_id="", tier="den_lead", alpha_handle="sara")
        tok_c = _server._issue_thread_token(tid_c, project_id="", tier="den_lead", alpha_handle="sara")

        # Human rebind to an unrelated seat X — mirrors the production path
        # (update_den_lead + _sync_den_lead_tokens(old, new)).
        tid_x = self._seed_harness("den-s1-x", role="alpha", status="done", cwd=self.repo_a)
        _projects.update_den_lead({"thread_id": tid_x})
        _server._sync_den_lead_tokens(tid_a, tid_x)

        def _stored_tier(tid):
            with _server._THREAD_TOKENS_LOCK:
                tok = _server._THREAD_TO_TOKEN.get(tid)
                rec = _server._THREAD_TOKENS.get(tok) if tok else None
                return str((rec or {}).get("tier") or "")

        for stale_tid, stale_tok in ((tid_a, tok_a), (tid_b, tok_b), (tid_c, tok_c)):
            self.assertNotEqual(_stored_tier(stale_tid), "den_lead", stale_tid)
            caller = _server._resolve_caller_from_headers({"Authorization": f"Bearer {stale_tok}"})
            self.assertNotEqual(caller.get("tier"), "den_lead", stale_tid)
        st, body = self._post_rule(self.proj_a["id"], "Bash(stale-s1:*)", tok_c)
        self.assertEqual(st, 403, body)
        self.assertIn(body.get("code"), ("cross_project_denied", "pup_approval_denied"), body)

        # Carry-over control: when the new seat IS the chain leaf, the leaf keeps
        # (or regains) its Den Lead record while the ancestors stay demoted.
        _server._sync_den_lead_tokens(tid_a, tid_c)
        self.assertEqual(_stored_tier(tid_c), "den_lead")
        self.assertNotEqual(_stored_tier(tid_a), "den_lead")
        self.assertNotEqual(_stored_tier(tid_b), "den_lead")

    def test_human_only_project_blocks_den_lead_rules(self):
        # Scenario 4: human_only delegation mode still walls the Den Lead off.
        _projects.update_project(self.proj_b["id"], {"permission_delegation": {"mode": "human_only"}})
        st, body = self._post_rule(self.proj_b["id"], "Bash(go test:*)", self.tok_den)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "human_approval_required")
        # The non-human_only project is unaffected.
        st, body = self._post_rule(self.proj_a["id"], "Bash(python -m unittest:*)", self.tok_den)
        self.assertEqual(st, 201, body)

    def test_solver_disabled_blocks_den_lead_rules(self):
        # Scenario 5: the can_solve_alpha_permissions kill switch still applies.
        _projects.update_den_lead({"can_solve_alpha_permissions": False})
        st, body = self._post_rule(self.proj_a["id"], "Bash(python -m unittest:*)", self.tok_den)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "den_lead_permission_solver_disabled")
        # Re-enabling restores the 201.
        _projects.update_den_lead({"can_solve_alpha_permissions": True})
        st, body = self._post_rule(self.proj_a["id"], "Bash(python -m unittest:*)", self.tok_den)
        self.assertEqual(st, 201, body)


class TestDenLeadGate0Rule6Parity(unittest.TestCase):
    """Scenario 6: Gate0 control-plane allow-list parity for the unbound Den Lead.

    The Den Lead is project-unbound by design (project_id=""), so its Rule #6
    cross-project Tier-2 routes must be allow-listed for caller_role='den_lead'
    even with no bound project. An unbound Project Alpha stays strictly
    fail-closed on those routes; beads stay bound-only; admin/DELETE stay Tier 3.
    """

    #: The mission's Rule #6 surface: every route the Den Lead needs to coordinate
    #: and solve cross-project Tier-2 permissions over loopback :4100.
    RULE6_COMMANDS = (
        "curl -X POST http://127.0.0.1:4100/api/projects/proj_1/permissions/rules -d hello",
        "curl -X POST http://127.0.0.1:4100/api/sessions/sess_1/approvals/req_1 -d hello",
        "curl -X POST http://127.0.0.1:4100/api/runs/launch -d hello",
        "curl -X POST http://127.0.0.1:4100/api/sessions/sess_1/reply -d hello",
        "curl -X POST http://127.0.0.1:4100/api/sessions/sess_1/clear -d hello",
        "curl -X POST http://127.0.0.1:4100/api/sessions/sess_1/stop -d hello",
        "curl -X POST http://127.0.0.1:4100/api/sessions/sess_1/archive -d hello",
        "curl -X POST http://127.0.0.1:4100/api/channels/sync -d hello",
        "curl -X POST http://127.0.0.1:4100/api/channels/ch_1/archive -d hello",
    )

    #: Tier-3 admin/config and DELETE routes: hard-denied for the Den Lead too.
    ADMIN_COMMANDS = (
        "curl -X POST http://127.0.0.1:4100/api/den-lead -d hello",
        "curl -X PATCH http://127.0.0.1:4100/api/den-lead -d hello",
        "curl -X POST http://127.0.0.1:4100/api/fleet/apply -d hello",
        "curl -X PATCH http://127.0.0.1:4100/api/fleet/policy -d hello",
        "curl -X POST http://127.0.0.1:4100/api/projects/proj_1 -d hello",
        "curl -X DELETE http://127.0.0.1:4100/api/projects/proj_1/permissions/rules/r_1",
        "curl -X DELETE http://127.0.0.1:4100/api/sessions/sess_1",
    )

    def _unit(self, command, role, project):
        return _permissions.evaluate_project_permission(
            project,
            "Bash",
            {"command": command},
            cwd=None,
            caller_role=role,
        )

    def test_den_lead_rule6_routes_are_tier1_with_no_project(self):
        # project=None (the Den Lead's unbound-by-design state).
        for command in self.RULE6_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "den_lead", None)
                self.assertEqual(res["tier"], 1, res)
                self.assertEqual(res["decision"], "auto_approve")
        # An unbound project dict (root_cwd, no id) behaves the same.
        for command in self.RULE6_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "den_lead", {"root_cwd": "C:/code/wolfepack"})
                self.assertEqual(res["tier"], 1, res)

    def test_den_lead_rule6_routes_tier1_via_powershell_forms(self):
        # The colon-attached PowerShell forms classify identically to curl.
        res = self._unit(
            "irm -Body:hello http://127.0.0.1:4100/api/runs/launch", "den_lead", None
        )
        self.assertEqual(res["tier"], 1, res)

    def test_unbound_alpha_stays_fail_closed_on_rule6_routes(self):
        # Security invariant: an unbound Project Alpha ('alpha', has_bound=False)
        # keeps the blanket Tier-3 wall on every Rule #6 route.
        for command in self.RULE6_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "alpha", None)
                self.assertEqual(res["tier"], 3, res)
                self.assertIn(BLANKET_NON_GET_4100_REASON, res["tier3_reasons"])

    def test_den_lead_admin_delete_and_beads_stay_tier3(self):
        for command in self.ADMIN_COMMANDS:
            with self.subTest(command=command):
                res = self._unit(command, "den_lead", None)
                self.assertEqual(res["tier"], 3, res)
        # Beads are project-scoped board writes: bound-only for every role.
        for command in (
            "curl -X POST http://127.0.0.1:4100/api/beads -d hello",
            "curl -X PATCH http://127.0.0.1:4100/api/beads/wp-1 -d hello",
        ):
            with self.subTest(command=command):
                res = self._unit(command, "den_lead", None)
                self.assertEqual(res["tier"], 3, res)


if __name__ == "__main__":
    unittest.main()