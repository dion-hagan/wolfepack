"""Hermetic regression tests for the v1.3.0 harness polish: Den Lead read-only reviews.

Covers:
- A Den Lead (#den, tier den_lead) may launch read-only plan-mode reviewer/pup/worker
  sessions nested under #den even when cwd overlaps a project with a live Lead Alpha
  seat; every write-capable, beta, explicitly-projected or foreign-parented launch
  still gets 403 live_lead_seat_exists.
- human_only projects, Den Lead seat launches and Tier-3 approvals remain hard walls.
- Read-only launches are audited in bridge-log.jsonl as mode den_readonly_review
  (never den_direct_wake).
- Native `howl run --role reviewer --model claude-*` metadata renders correctly in
  GET /api/sessions: sidebar nesting under the Den Lead thread, provider and billing
  fields, and no model mismatch.

All state lives in throwaway temp dirs (tests._isolation sandbox plus per-test patching
of the module-level paths); live ~/.claude and ~/.wolfepack are never read or written.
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
import projects as _projects
import providers as _providers
import server as _server


class _FakeWarmWorker:
    """Minimal live worker stub for approval-wall tests."""

    def __init__(self, worker_id="w-polish-1"):
        self.worker_id = worker_id
        self.responses = []
        self._alive = True

    def is_alive(self):
        return self._alive

    def send_control_response(
        self,
        request_id,
        *,
        allow,
        raw_input=None,
        updated_permissions=None,
        deny_message="",
    ):
        self.responses.append({
            "request_id": request_id,
            "allow": allow,
            "raw_input": raw_input,
            "updated_permissions": updated_permissions,
            "deny_message": deny_message,
        })


class _HarnessPolishMixin:
    """Isolated temp WolfeDen HTTP server with stubbed launches and sessions.

    Mirrors tests/test_den_lead.py's _HermeticDenLeadMixin: every module-level path is
    redirected into a per-test temp dir so live ~/.claude / ~/.wolfepack are untouched.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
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
        self.extra_ok = self.tmp / "extra-shared"
        for d in (self.repo_a, self.repo_b, self.extra_ok):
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

        self.delivered_bridge_msgs = []
        self.launched_workers = []
        self.assign_calls = []
        self._workers_by_session = {}

        def _fake_launch_worker(model, cwd, mode, run_id, label, task_file, **kwargs):
            self.launched_workers.append({
                "model": model,
                "cwd": cwd,
                "mode": mode,
                "run_id": run_id,
                "label": label,
                "kwargs": kwargs,
            })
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

        def _fake_deliver(thread_id, message_text, *, is_bridge_reply=False):
            self.delivered_bridge_msgs.append({
                "thread_id": thread_id,
                "message_text": message_text,
                "is_bridge_reply": is_bridge_reply,
            })
            return True, ""

        _orig_assign = _projects.assign_thread_project

        def _recording_assign(thread_id, project_id, **kwargs):
            self.assign_calls.append((str(thread_id), str(project_id or "")))
            return _orig_assign(thread_id, project_id, **kwargs)

        self._patches = [
            mock.patch.object(_server, "_launch_worker", side_effect=_fake_launch_worker),
            mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver),
            mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None),
            mock.patch.object(_server, "_find_claude_exe", return_value=None),
            mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
            mock.patch.object(_projects, "assign_thread_project", side_effect=_recording_assign),
            mock.patch.object(
                _server._WARM_POOL,
                "get_worker",
                side_effect=lambda sk: self._workers_by_session.get(sk),
            ),
            mock.patch.object(_server._WARM_POOL, "is_busy", return_value=False),
            mock.patch.object(_server._WARM_POOL, "stop", return_value=None),
            mock.patch.object(
                _providers,
                "resolve_execution_route",
                side_effect=lambda model, routing_policy=None, effort="", engine_mode=None, **kwargs: {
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
        hdrs = dict(headers or {})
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

    def _seed_harness(self, run_id, *, role="pup", status="done", cwd=None, project_id="", label="", compaction_count=0):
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


class TestV130HarnessPolishDenLeadReadonlyReviews(_HarnessPolishMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # Project A has a live Lead Alpha seat (Torin); Project B has none.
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
        self.alpha_a = self._seed_harness("alpha-a", role="alpha", status="done", cwd=self.repo_a, project_id=self.proj_a["id"])
        self.beta_a = self._seed_harness("beta-a", role="beta", status="done", cwd=self.repo_a, project_id=self.proj_a["id"])
        self.beta_b = self._seed_harness("beta-b", role="beta", status="done", cwd=self.repo_b, project_id=self.proj_b["id"])
        self.den_tid = self._seed_harness("sara-den-main", role="den_lead", status="done", cwd=self.repo_a)

        _projects.set_project_lead_seat(self.proj_a["id"], lead_alpha_handle="torin", lead_thread_id=self.alpha_a)
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": self.den_tid, "model_stack_id": "neon"})

        self.tok_den = _server._issue_thread_token(self.den_tid, project_id="", tier="den_lead", alpha_handle="sara")

    def _launch(self, payload):
        return self._req("POST", "/api/runs/launch", payload, headers=self._auth(self.tok_den))

    def _audit_entries(self, mode, limit=50):
        return [e for e in _bridge.list_bridge_log(limit=limit) if e.get("mode") == mode]

    def test_readonly_reviewer_allowed_over_live_lead_cwd(self):
        # Group 1 (core): plan-mode reviewer nested under #den, cwd overlaps a project
        # with a live Lead Alpha seat -> allowed, nested, audited as den_readonly_review.
        st, body = self._launch({
            "model": "claude-opus",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "role": "reviewer",
            "parent_id": self.den_tid,
            "prompt": "Review diff",
        })
        self.assertEqual(st, 202, body)
        worker = self.launched_workers[-1]
        self.assertEqual(worker["kwargs"].get("role"), "reviewer")
        self.assertEqual(worker["mode"], "plan")
        self.assertEqual(worker["kwargs"].get("parent_session_id"), self.den_tid)

        ro = self._audit_entries("den_readonly_review")
        self.assertEqual(len(ro), 1, ro)
        self.assertEqual(ro[0]["to_project_id"], self.proj_a["id"])
        self.assertEqual(ro[0]["to_thread_id"], body["id"])
        self.assertEqual(ro[0]["from_project_id"], "den")
        self.assertEqual(ro[0]["from_alpha_handle"], "sara")
        self.assertEqual(ro[0]["from_thread_id"], self.den_tid)
        self.assertIn("reviewer", ro[0]["detail"])
        # Never audited as a direct wake.
        self.assertEqual(self._audit_entries("den_direct_wake"), [])

    def test_readonly_variants_auto_nest_den_slug_and_roles(self):
        # parent_id omitted -> auto-nests under the Den Lead thread.
        st, body = self._launch({
            "model": "claude-opus",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "role": "reviewer",
            "prompt": "Review without explicit parent",
        })
        self.assertEqual(st, 202, body)
        self.assertEqual(self.launched_workers[-1]["kwargs"].get("parent_session_id"), self.den_tid)

        # project_id "den" -> the virtual slug is cleared, never assigned as a project.
        st, body = self._launch({
            "model": "claude-opus",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "role": "reviewer",
            "project_id": "den",
            "parent_id": self.den_tid,
            "prompt": "Review via the #den slug",
        })
        self.assertEqual(st, 202, body)
        self.assertFalse(any(pid == "den" for _tid, pid in self.assign_calls), self.assign_calls)
        self.assertFalse(any(tid == body["id"] for tid, _pid in self.assign_calls), self.assign_calls)
        self.assertEqual(self.launched_workers[-1]["kwargs"].get("parent_session_id"), self.den_tid)

        # Roles "pup" and "worker" also qualify for the read-only exception.
        for role in ("pup", "worker"):
            st, body = self._launch({
                "model": "claude-opus",
                "cwd": str(self.repo_a),
                "permission_mode": "plan",
                "tier": "pup",
                "role": role,
                "parent_id": self.den_tid,
                "prompt": "Read-only %s pass" % role,
            })
            self.assertEqual(st, 202, (role, body))
            self.assertEqual(self.launched_workers[-1]["kwargs"].get("role"), role)

        # tier "reviewer" (no explicit role) normalizes to a pup-tier reviewer.
        st, body = self._launch({
            "model": "claude-opus",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "reviewer",
            "parent_id": self.den_tid,
            "prompt": "Read-only reviewer tier",
        })
        self.assertEqual(st, 202, body)
        self.assertEqual(self.launched_workers[-1]["kwargs"].get("role"), "reviewer")

        # A read-only launch into a project WITHOUT a live lead seat is also audited.
        st, body = self._launch({
            "model": "claude-opus",
            "cwd": str(self.repo_b),
            "permission_mode": "plan",
            "tier": "pup",
            "role": "reviewer",
            "parent_id": self.den_tid,
            "prompt": "Read-only review of the no-live-lead project",
        })
        self.assertEqual(st, 202, body)
        self.assertEqual(self.launched_workers[-1]["kwargs"].get("parent_session_id"), self.den_tid)

        ro = self._audit_entries("den_readonly_review")
        self.assertEqual(len(ro), 6, ro)
        self.assertTrue(any(e["to_project_id"] == self.proj_b["id"] for e in ro), ro)
        self.assertEqual(self._audit_entries("den_direct_wake"), [])

    def test_write_modes_and_non_den_launches_still_blocked(self):
        # Group 2 (security invariant): every write-capable mode keeps
        # 403 live_lead_seat_exists, with project_id omitted AND with the explicit project.
        for mode in ("acceptEdits", "default", "auto", "manual", "dontAsk", "bypassPermissions"):
            st, body = self._launch({
                "model": "deepseek",
                "cwd": str(self.repo_a),
                "permission_mode": mode,
                "tier": "pup",
                "role": "reviewer",
                "prompt": "Blocked %s launch" % mode,
            })
            self.assertEqual(st, 403, (mode, body))
            self.assertEqual(body["code"], "live_lead_seat_exists", mode)
            st, body = self._launch({
                "model": "deepseek",
                "cwd": str(self.repo_a),
                "permission_mode": mode,
                "tier": "pup",
                "role": "reviewer",
                "project_id": self.proj_a["id"],
                "prompt": "Blocked %s launch (explicit project)" % mode,
            })
            self.assertEqual(st, 403, (mode, body))
            self.assertEqual(body["code"], "live_lead_seat_exists", mode)

        # Beta tier with plan mode is never a read-only review.
        st, body = self._launch({
            "model": "deepseek",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "beta",
            "prompt": "Blocked beta plan launch",
        })
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # Plan mode but explicitly targeting the project (not #den-scoped).
        st, body = self._launch({
            "model": "deepseek",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "role": "reviewer",
            "project_id": self.proj_a["id"],
            "prompt": "Blocked explicit-project plan launch",
        })
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # Plan mode but parented under Project A's Alpha instead of #den.
        st, body = self._launch({
            "model": "deepseek",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "role": "reviewer",
            "parent_id": self.alpha_a,
            "prompt": "Blocked foreign-parent plan launch",
        })
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # Plan mode with a non-review role is not a read-only review.
        st, body = self._launch({
            "model": "deepseek",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "role": "beta",
            "prompt": "Blocked role-spoof plan launch",
        })
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # Plan mode with mismatched parent_id (Den) and foreign parent_session_id is rejected.
        st, body = self._launch({
            "model": "deepseek",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "role": "reviewer",
            "parent_id": self.den_tid,
            "parent_session_id": self.alpha_a,
            "prompt": "Blocked split-parent plan launch",
        })
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # Unknown tier that _execute_launch would normalize to pup still hits the guard.
        st, body = self._launch({
            "model": "deepseek",
            "cwd": str(self.repo_a),
            "permission_mode": "acceptEdits",
            "tier": "custom_worker",
            "prompt": "Blocked unknown-tier write launch",
        })
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # Nothing launched, nothing audited.
        self.assertEqual(self.launched_workers, [])
        self.assertEqual(self._audit_entries("den_readonly_review"), [])
        self.assertEqual(self._audit_entries("den_direct_wake"), [])

    def test_human_only_project_den_seat_and_tier3_walls(self):
        # Group 3: launching a Den Lead seat remains Human/CEO-only.
        st, body = self._launch({
            "model": "deepseek",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "den_lead",
            "prompt": "Denied den seat launch",
        })
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")

        # A human_only project blocks even the read-only plan exception (cwd-overlap path).
        _projects.update_project(self.proj_a["id"], {"permission_delegation": {"mode": "human_only"}})
        st, body = self._launch({
            "model": "deepseek",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "role": "reviewer",
            "parent_id": self.den_tid,
            "prompt": "Blocked in human_only project",
        })
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")
        self.assertEqual(body["project_slug"], "wolfepack")

        # ...and on the explicit-project path, for both plan and write modes.
        st, body = self._launch({
            "model": "deepseek",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "tier": "pup",
            "role": "reviewer",
            "project_id": self.proj_a["id"],
            "prompt": "Blocked explicit human_only plan launch",
        })
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")
        st, body = self._launch({
            "model": "deepseek",
            "cwd": str(self.repo_a),
            "permission_mode": "acceptEdits",
            "tier": "pup",
            "project_id": self.proj_a["id"],
            "prompt": "Blocked explicit human_only write launch",
        })
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")
        self.assertEqual(self.launched_workers, [])
        self.assertEqual(self._audit_entries("den_readonly_review"), [])

    def test_tier3_approval_wall_unchanged(self):
        worker = _FakeWarmWorker("w-polish-t3")
        self._workers_by_session[self.alpha_a] = worker
        _server._APPROVALS.add(
            self.alpha_a,
            "req-polish-t3",
            {
                "request_id": "req-polish-t3",
                "session_key": self.alpha_a,
                "tool_name": "Read",
                "target_summary": ".env",
                "permission_tier": 3,
                "human_only": True,
                "protected_blocked": True,
                "is_safety_check": False,
                "project_id": self.proj_a["id"],
            },
            {"_worker_id": "w-polish-t3", "_project_id": self.proj_a["id"], "_permission_tier": 3},
        )
        # Den Lead still cannot resolve a Tier-3 secret approval.
        for act in ("allow_once", "allow_for_project", "allow_save"):
            st, body = self._req(
                "POST",
                f"/api/sessions/{self.alpha_a.replace(':', '%3A')}/approvals/req-polish-t3",
                {"action": act},
                headers=self._auth(self.tok_den),
            )
            self.assertEqual(st, 403, (act, body))
            self.assertEqual(body["code"], "human_approval_required")

    def _seed_native_howl_reviewer(self, run_id, *, model, resolved_model, actual_model, label, session_id):
        """Write the meta/events pair a native `howl run --role reviewer` leaves behind."""
        meta = {
            "run_id": run_id,
            "label": label,
            "role": "reviewer",
            "model": model,
            "requested_model": model,
            "resolved_model": resolved_model,
            "transport": "claude_cli",
            "billing_source": "plan",
            "billing_label": "Claude Plan",
            "fallback_level": 0,
            "fallback_notice": "",
            "cwd": str(self.repo_a),
            "permission_mode": "plan",
            "effort": None,
            "pack_id": "claude",
            "sender": "orchestrator",
            "parent_session_id": self.den_tid,
            "status": "done",
            "pid": None,
            "started_at": "2026-12-19T00:00:00Z",
            "updated_at": "2026-12-19T00:01:00Z",
            "finished_at": "2026-12-19T00:01:00Z",
            "exit_code": 0,
            "duration_s": 60.0,
            "session_id": session_id,
            "usage": None,
        }
        (self.runs_dir / f"{run_id}.meta.json").write_text(
            json.dumps(meta, indent=2) + "\n", encoding="utf-8"
        )
        (self.runs_dir / f"{run_id}.events.jsonl").write_text(
            json.dumps({
                "type": "assistant",
                "message": {"model": actual_model, "role": "assistant", "content": []},
                "timestamp": "2026-12-19T00:00:30Z",
            }) + "\n",
            encoding="utf-8",
        )
        return f"harness:{run_id}"

    def test_sessions_render_native_howl_reviewer_metadata(self):
        # Group 4: sidebar nesting + billing/provider metadata for native howl reviewers.
        self._seed_native_howl_reviewer(
            "howl-opus-review",
            model="claude-opus",
            resolved_model="Anthropic/claude-opus",
            actual_model="claude-opus-4-6",
            label="Review PR 4821",
            session_id="33333333-3333-4333-8333-333333333333",
        )
        self._seed_native_howl_reviewer(
            "howl-sonnet-review",
            model="claude-sonnet",
            resolved_model="Anthropic/claude-sonnet",
            actual_model="claude-sonnet-4-5",
            label="Review PR 4822",
            session_id="44444444-4444-4444-8444-444444444444",
        )
        self._seed_native_howl_reviewer(
            "howl-haiku-review",
            model="claude-haiku",
            resolved_model="Anthropic/claude-haiku",
            actual_model="claude-haiku-4-5",
            label="Review PR 4823",
            session_id="55555555-5555-4555-8555-555555555555",
        )
        _server._invalidate_sessions_cache()

        saved_api_key = os.environ.pop("ANTHROPIC_API_KEY", None)
        try:
            st, body = self._req("GET", "/api/sessions", headers=self._auth(self.tok_den))
        finally:
            if saved_api_key is not None:
                os.environ["ANTHROPIC_API_KEY"] = saved_api_key
        self.assertEqual(st, 200, body)
        by_id = {s["id"]: s for s in body["sessions"]}
        for run_id in ("howl-opus-review", "howl-sonnet-review", "howl-haiku-review"):
            sess = by_id.get(f"harness:{run_id}")
            self.assertIsNotNone(sess, run_id)
            self.assertEqual(sess["parent_id"], self.den_tid, run_id)
            self.assertEqual(sess["role"], "reviewer", run_id)
            self.assertEqual(sess["permission_mode"], "plan", run_id)
            self.assertEqual(sess["provider_id"], "claude", run_id)
            self.assertEqual(sess["billing_source"], "plan", run_id)
            self.assertEqual(sess["billing_label"], "Claude Plan", run_id)
            self.assertFalse(sess["model_mismatch"], run_id)


if __name__ == "__main__":
    unittest.main()
