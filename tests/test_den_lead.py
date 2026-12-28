"""Hermetic unit and HTTP API tests for Level 4: Den Lead (Meta-Alpha).

Covers M1 requirements from docs/specs/den-lead-meta-alpha-spec.md:
- den-lead.json atomic store, promotion unbinding, and reserved '#den' slug
- tier='den_lead' caller resolution, token persistence, WOLFEDEN_SCOPE=den,
  and auto-rotation rebinding
- Global read-all endpoints + GET /api/approvals
- Direct-wake guardrail (only_when_no_live_lead) on /reply and /runs/launch
  plus den_direct_wake audit log entries
- Cross-project Tier-2 permission solver (preserving Tier-3 & human_only)
- '#den' virtual bridge target round-trip & /api/den-lead endpoints

wp-nf3 (Deduplicate Den Lead thread: pin standard thread card in #denLeadCard
slot) adds static/CSS invariants, a Node harness over the verbatim dedup
helpers and a Playwright E2E for the pinned card, subtree, dedup gating and
fallbacks. wp-06a.9 (Keep the Den Lead card pinned across all project views)
extends the dedup gating, click/focus consistency and E2E coverage to project
views.
"""

import http.client
import json
import os
import pathlib
import re
import shutil
import subprocess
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
import server as _server

INDEX_HTML = ROOT / "packages" / "wolfeden" / "index.html"

# Marker comments delimiting the wp-nf3 blocks in index.html.
_MARKER_CSS = "/* --- Den Lead Pinned Card & Dedup Polish (wp-nf3) --- */"
_MARKER_CSS_END = "/* --- End Den Lead Pinned Card & Dedup Polish (wp-nf3) --- */"
_MARKER_HELPERS = "// --- Den Lead Deduplication Helpers (wp-nf3) ---"
_MARKER_HELPERS_END = "// --- End Den Lead Deduplication Helpers (wp-nf3) ---"

# Gold tokens declared on :root (dark) and re-declared for every light prefix.
DEN_LEAD_GOLD_TOKENS = (
    "--den-lead-gold",
    "--den-lead-gold-soft",
    "--den-lead-gold-hover",
    "--den-lead-gold-border",
    "--den-lead-gold-guide",
    "--den-lead-crown-text",
    "--den-lead-crown-bg",
    "--den-lead-crown-border",
    "--den-lead-card-bg",
    "--den-lead-approvals-bg",
    "--den-lead-approvals-border",
    "--den-lead-approvals-text",
)

# The three theme prefixes the light-mode parity rules must cover.
LIGHT_PREFIXES = (
    ':root[data-theme="light"]',
    "body.theme-light",
    "body.light",
)

# Assertions run inside every Node harness on top of the extracted helpers.
_JS_ASSERT_PRELUDE = """
function assert(cond, msg) {
  if (!cond) throw new Error("assert failed: " + msg);
}
function assertEq(actual, expected, msg) {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a !== e) throw new Error((msg || "assertEq") + ": expected " + e + ", got " + a);
}
"""


def _extract_block(html, start_marker, end_marker):
    """Slice the text between two marker comments (start marker included)."""
    assert html.count(start_marker) == 1, "marker not unique: %r" % start_marker
    assert html.count(end_marker) == 1, "marker not unique: %r" % end_marker
    start = html.index(start_marker)
    end = html.index(end_marker, start)
    return html[start:end]


def _extract_inline_js(html):
    """All inline <script> bodies concatenated (same recipe as the sibling suites)."""
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


class _FakeWarmWorker:
    """Minimal live worker stub for testing mid-turn approval resolution."""

    def __init__(self, worker_id="w-den-1"):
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


class _HermeticDenLeadMixin:
    """Isolated temp WolfeDen HTTP server with stubbed launches and sessions."""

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
                # On by default in the frontend; disable here so seeded "done"
                # Pups are never auto-archived out from under a test.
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

        self.delivered_bridge_msgs = []
        self.launched_workers = []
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

        self._patches = [
            mock.patch.object(_server, "_launch_worker", side_effect=_fake_launch_worker),
            mock.patch.object(_server, "_deliver_bridge_message_to_thread", side_effect=_fake_deliver),
            mock.patch.object(_server, "_capture_turn_checkpoint_safe", return_value=None),
            mock.patch.object(_server, "_find_claude_exe", return_value=None),
            mock.patch.object(_server, "_list_claude_sessions", return_value=[]),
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
                # server.py now also passes engine_mode=... (and friends) through to
                # the resolver; absorb extra kwargs so this fixture cannot drift
                # behind the real signature (wp-4y0.58).
                side_effect=lambda model, routing_policy=None, **kwargs: {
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


class TestDenLeadStoreAndIdentity(_HermeticDenLeadMixin, unittest.TestCase):
    def test_den_lead_store_unassigns_legacy_project_and_reserved_slug(self):
        # Reserved '#den' slug cannot be explicitly created or edited onto a project.
        st, body = self._req("POST", "/api/projects", {"name": "Den Control", "slug": "den", "root_cwd": str(self.repo_a)})
        self.assertEqual(st, 400, body)
        self.assertIn("reserved", body.get("error", "").lower())

        # Auto-slugifying a project named "Den" deduplicates cleanly to "den-2".
        st, body = self._req("POST", "/api/projects", {"name": "Den", "root_cwd": str(self.repo_a)})
        self.assertEqual(st, 201, body)
        proj = body["project"]
        self.assertEqual(proj["slug"], "den-2")

        # Updating explicit slug to "#den" is also rejected.
        st, body = self._req("PATCH", f"/api/projects/{proj['id']}", {"slug": "#den"})
        self.assertEqual(st, 400, body)
        self.assertIn("reserved", body.get("error", "").lower())

        # Promote a thread previously assigned to proj -> clears both thread_projects and lead_thread_id.
        tid = self._seed_harness("sara-den", role="alpha", project_id=proj["id"])
        _projects.set_project_lead_seat(proj["id"], lead_alpha_handle="sara", lead_thread_id=tid)
        old_tok = _server._issue_thread_token(tid, project_id=proj["id"], tier="alpha", alpha_handle="sara")

        st, body = self._req("PATCH", "/api/den-lead", {
            "alpha_handle": "@sara",
            "thread_id": tid,
            "model_stack_id": "neon",
        })
        self.assertEqual(st, 200, body)
        dl = body["den_lead"]
        self.assertEqual(dl["alpha_handle"], "sara")
        self.assertEqual(dl["thread_id"], tid)
        self.assertEqual(dl["model_stack_id"], "neon")
        self.assertEqual(dl["scope"], "den")
        self.assertEqual(dl["seat_status"], "idle")

        # Legacy single-project binding was cleared cleanly.
        proj_after = _projects.get_project(proj["id"])
        self.assertIsNone(proj_after["lead_thread_id"])
        tp = _projects.load_projects_state()["thread_projects"]
        self.assertNotIn(tid, tp)

        # Caller resolution & _thread_env reflect den_lead + WOLFEDEN_SCOPE=den.
        caller = _server._resolve_caller_from_headers({"Authorization": f"Bearer {old_tok}"})
        self.assertEqual(caller["tier"], "den_lead")
        self.assertEqual(caller["project_id"], "")
        self.assertEqual(caller["scope"], "den")
        self.assertEqual(caller["alpha_handle"], "sara")

        env = _server._thread_env(tid)
        self.assertEqual(env.get("WOLFEDEN_SCOPE"), "den")
        self.assertNotIn("WOLFEDEN_PROJECT_ID", env)
        self.assertTrue(env.get("WOLFEDEN_THREAD_TOKEN"))

        # Unbinding Den Lead demotes the previous thread's runtime token cleanly.
        st, body = self._req("PATCH", "/api/den-lead", {"thread_id": None})
        self.assertEqual(st, 200, body)
        self.assertIsNone(body["den_lead"]["thread_id"])
        caller_after = _server._resolve_caller_from_headers({"Authorization": f"Bearer {old_tok}"})
        self.assertNotEqual(caller_after["tier"], "den_lead")

        # Bind -> rebind -> unbind: neither stale token may still act as den_lead.
        tid2 = self._seed_harness("sara-den-2", role="alpha")
        tok2 = _server._issue_thread_token(tid2, project_id="", tier="den_lead", alpha_handle="sara")
        st, _ = self._req("PATCH", "/api/den-lead", {"thread_id": tid})
        self.assertEqual(st, 200)
        st, _ = self._req("PATCH", "/api/den-lead", {"thread_id": tid2})
        self.assertEqual(st, 200)
        st, _ = self._req("PATCH", "/api/den-lead", {"thread_id": None})
        self.assertEqual(st, 200)
        self.assertNotEqual(_server._resolve_caller_from_headers({"Authorization": f"Bearer {old_tok}"})["tier"], "den_lead")
        self.assertNotEqual(_server._resolve_caller_from_headers({"Authorization": f"Bearer {tok2}"})["tier"], "den_lead")

        # Unauthenticated X-WolfeDen-Thread-Id naming the Den Lead thread must be rejected (401).
        st, _ = self._req("PATCH", "/api/den-lead", {"thread_id": tid})
        self.assertEqual(st, 200)
        for method, path, payload in (
            ("GET", "/api/approvals", None),
            ("GET", "/api/den-lead", None),
            ("POST", "/api/projects", {"name": "Spoof", "root_cwd": str(self.repo_a)}),
            ("PATCH", f"/api/projects/{proj['id']}", {"description": "spoofed"}),
        ):
            st_u, body_u = self._req(method, path, payload, headers={"X-WolfeDen-Thread-Id": tid})
            self.assertEqual(st_u, 401, (method, path, body_u))
            self.assertEqual(body_u["code"], "invalid_thread_token")

    def test_auto_rotation_rebinds_den_lead_and_issues_new_token(self):
        old_tid = self._seed_harness("den-shift-1", role="den_lead", status="done", compaction_count=2)
        st, body = self._req("PATCH", "/api/den-lead", {"alpha_handle": "sara", "thread_id": old_tid})
        self.assertEqual(st, 200, body)

        res = _server._rotate_harness_thread("den-shift-1", reason="compaction_limit", trigger_recall=False)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["rotated"], res)
        new_tid = res["new_id"]
        self.assertNotEqual(new_tid, old_tid)

        dl = _projects.load_den_lead()
        self.assertEqual(dl["thread_id"], new_tid)
        self.assertNotIn(new_tid, _projects.load_projects_state()["thread_projects"])

        # New shift receives a tier='den_lead' token and WOLFEDEN_SCOPE=den.
        env_new = _server._thread_env(new_tid)
        self.assertEqual(env_new.get("WOLFEDEN_SCOPE"), "den")
        self.assertNotIn("WOLFEDEN_PROJECT_ID", env_new)
        caller_new = _server._resolve_caller_from_headers({"Authorization": f"Bearer {env_new['WOLFEDEN_THREAD_TOKEN']}"})
        self.assertEqual(caller_new["tier"], "den_lead")
        self.assertEqual(caller_new["alpha_handle"], "sara")

    def test_den_lead_launch_endpoint_human_only_and_reuse(self):
        st, body = self._req("PATCH", "/api/den-lead", {"alpha_handle": "sara", "model_stack_id": "claude"})
        self.assertEqual(st, 200, body)

        # Fresh launch boots a new Den Lead seat (202).
        st, body = self._req("POST", "/api/den-lead/launch", {})
        self.assertEqual(st, 202, body)
        self.assertFalse(body["reused"])
        launched_tid = body["thread_id"]
        self.assertEqual(_projects.load_den_lead()["thread_id"], launched_tid)

        # Second launch reuses the live seat (200).
        st, body = self._req("POST", "/api/den-lead/launch", {})
        self.assertEqual(st, 200, body)
        self.assertTrue(body["reused"])
        self.assertEqual(body["thread_id"], launched_tid)

        # Non-human callers (even Den Lead itself!) get 403 human_approval_required on PATCH & /launch.
        dl_tok = _server._issue_thread_token(launched_tid, project_id="", tier="den_lead", alpha_handle="sara")
        st, body = self._req("PATCH", "/api/den-lead", {"alpha_handle": "wolfe"}, headers=self._auth(dl_tok))
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")

        st, body = self._req("POST", "/api/den-lead/launch", {}, headers=self._auth(dl_tok))
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")


class TestDenLeadGovernanceGuardrailsAndBridge(_HermeticDenLeadMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # Create Project A (live Lead Alpha Torin) and Project B (offline Lead Alpha Wolfe).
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
        # Project B has no live Lead Alpha seat (lead_thread_id=None).
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": self.den_tid, "model_stack_id": "neon"})

        self.tok_den = _server._issue_thread_token(self.den_tid, project_id="", tier="den_lead", alpha_handle="sara")
        self.tok_alpha_a = _server._issue_thread_token(self.alpha_a, project_id=self.proj_a["id"], tier="alpha", alpha_handle="torin")
        self.tok_beta_a = _server._issue_thread_token(self.beta_a, project_id=self.proj_a["id"], tier="beta")

    def test_den_lead_global_read_visibility(self):
        # Sessions: Den Lead sees both projects and can filter by ?project_id=.
        st, body = self._req("GET", "/api/sessions", headers=self._auth(self.tok_den))
        self.assertEqual(st, 200, body)
        ids = {s["id"] for s in body["sessions"]}
        self.assertIn(self.alpha_a, ids)
        self.assertIn(self.beta_b, ids)

        st, body = self._req("GET", f"/api/sessions?project_id={self.proj_b['id']}", headers=self._auth(self.tok_den))
        self.assertEqual(st, 200, body)
        self.assertEqual({s["id"] for s in body["sessions"]}, {self.beta_b})

        # Single project detail, memory, fence-events, permissions across both projects.
        for pid in (self.proj_a["id"], self.proj_b["id"]):
            st, body = self._req("GET", f"/api/projects/{pid}", headers=self._auth(self.tok_den))
            self.assertEqual(st, 200, body)
            self.assertEqual(body["project"]["id"], pid)
            st, _ = self._req("GET", f"/api/projects/{pid}/memory", headers=self._auth(self.tok_den))
            self.assertEqual(st, 200)
            st, _ = self._req("GET", f"/api/projects/{pid}/fence-events", headers=self._auth(self.tok_den))
            self.assertEqual(st, 200)
            st, _ = self._req("GET", f"/api/projects/{pid}/permissions", headers=self._auth(self.tok_den))
            self.assertEqual(st, 200)

        # Project Alpha A cannot read Project B's private endpoints.
        st, body = self._req("GET", f"/api/projects/{self.proj_b['id']}", headers=self._auth(self.tok_alpha_a))
        self.assertEqual(st, 403, body)
        st, body = self._req("GET", f"/api/projects/{self.proj_b['id']}/memory", headers=self._auth(self.tok_alpha_a))
        self.assertEqual(st, 403, body)
        st, body = self._req("GET", f"/api/projects/{self.proj_b['id']}/permissions", headers=self._auth(self.tok_alpha_a))
        self.assertEqual(st, 403, body)

    def test_direct_wake_guardrail_on_reply_and_launch(self):
        # Project A has a LIVE Lead Alpha -> direct reply to Beta A returns 403 live_lead_seat_exists.
        st, body = self._req(
            "POST",
            f"/api/sessions/{self.beta_a.replace(':', '%3A')}/reply",
            {"message": "Hey beta"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")
        self.assertEqual(body["lead_thread_id"], self.alpha_a)
        self.assertEqual(body["project_slug"], "wolfepack")

        # Project A has a LIVE Lead Alpha -> launching a Beta/Pup inside Project A returns 403 live_lead_seat_exists.
        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "deepseek",
                "cwd": str(self.repo_a),
                "permission_mode": "acceptEdits",
                "tier": "pup",
                "project_id": self.proj_a["id"],
                "prompt": "Run scout",
            },
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # Den Lead CAN launch a Den-level scout (project_id="" and cwd outside any live-lead project).
        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "deepseek",
                "cwd": str(self.extra_ok),
                "permission_mode": "plan",
                "tier": "pup",
                "prompt": "Global scout",
            },
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 202, body)

        # Even when project_id is omitted, a write-capable launch whose cwd is inside Project A
        # (live lead) is refused!
        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "deepseek",
                "cwd": str(self.repo_a),
                "permission_mode": "acceptEdits",
                "tier": "pup",
                "prompt": "Write into repo A without project_id",
            },
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "live_lead_seat_exists")

        # Read-only exception: a plan-mode reviewer nested under #den MAY overlap the live-lead
        # project cwd -> 202, auto-nested under the Den Lead thread, and audited as
        # den_readonly_review (never den_direct_wake).
        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "deepseek",
                "cwd": str(self.repo_a),
                "permission_mode": "plan",
                "tier": "pup",
                "role": "reviewer",
                "prompt": "Read-only review of repo A",
            },
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 202, body)
        self.assertEqual(self.launched_workers[-1]["kwargs"].get("parent_session_id"), self.den_tid)
        ro = [e for e in _bridge.list_bridge_log(limit=20) if e.get("mode") == "den_readonly_review"]
        self.assertEqual(len(ro), 1)
        self.assertEqual(ro[0]["to_project_id"], self.proj_a["id"])
        self.assertEqual(ro[0]["from_alpha_handle"], "sara")
        self.assertEqual(ro[0]["from_thread_id"], self.den_tid)

        # direct_wake_policy='never' returns 403 direct_wake_disabled even when no live lead exists.
        _projects.update_den_lead({"direct_wake_policy": "never"})
        st, body = self._req(
            "POST",
            f"/api/sessions/{self.beta_b.replace(':', '%3A')}/reply",
            {"message": "Blocked by never policy"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "direct_wake_disabled")
        _projects.update_den_lead({"direct_wake_policy": "only_when_no_live_lead"})

        # Project B has NO live Lead Alpha -> direct reply to Beta B succeeds (202) AND logs den_direct_wake!
        st, body = self._req(
            "POST",
            f"/api/sessions/{self.beta_b.replace(':', '%3A')}/reply",
            {"message": "Emergency unblock while lead is offline"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 202, body)

        log_entries = _bridge.list_bridge_log(limit=20)
        dw = [e for e in log_entries if e.get("mode") == "den_direct_wake"]
        self.assertEqual(len(dw), 1, log_entries)
        self.assertEqual(dw[0]["to_project_id"], self.proj_b["id"])
        self.assertEqual(dw[0]["to_thread_id"], self.beta_b)
        self.assertEqual(dw[0]["from_alpha_handle"], "sara")

        # Project B has NO live Lead Alpha -> direct Pup launch succeeds (202) AND logs den_direct_wake.
        st, body = self._req(
            "POST",
            "/api/runs/launch",
            {
                "model": "deepseek",
                "cwd": str(self.repo_b),
                "permission_mode": "acceptEdits",
                "tier": "pup",
                "project_id": self.proj_b["id"],
                "prompt": "Check repo B status",
            },
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 202, body)
        dw2 = [e for e in _bridge.list_bridge_log(limit=20) if e.get("mode") == "den_direct_wake"]
        self.assertEqual(len(dw2), 2)

    def test_cross_project_tier2_permission_solver_and_tier3_human_only_walls(self):
        worker_a = _FakeWarmWorker("w-alpha-a")
        worker_b = _FakeWarmWorker("w-beta-b")
        self._workers_by_session[self.alpha_a] = worker_a
        self._workers_by_session[self.beta_b] = worker_b

        # Seed a Tier-2 pending approval on Project A's Alpha thread + a Tier-3 approval + a Project B Beta approval.
        _server._APPROVALS.add(
            self.alpha_a,
            "req-alpha-t2",
            {
                "request_id": "req-alpha-t2",
                "session_key": self.alpha_a,
                "tool_name": "Bash",
                "target_summary": "python -m unittest tests/test_foo.py",
                "suggested_rule": "Bash(python -m unittest:*)",
                "permission_tier": 2,
                "human_only": False,
                "protected_blocked": False,
                "is_safety_check": False,
                "project_id": self.proj_a["id"],
            },
            {"_worker_id": "w-alpha-a", "_project_id": self.proj_a["id"], "_permission_tier": 2},
        )
        _server._APPROVALS.add(
            self.alpha_a,
            "req-alpha-t3",
            {
                "request_id": "req-alpha-t3",
                "session_key": self.alpha_a,
                "tool_name": "Read",
                "target_summary": ".env",
                "permission_tier": 3,
                "human_only": True,
                "protected_blocked": True,
                "is_safety_check": False,
                "project_id": self.proj_a["id"],
            },
            {"_worker_id": "w-alpha-a", "_project_id": self.proj_a["id"], "_permission_tier": 3},
        )
        _server._APPROVALS.add(
            self.beta_b,
            "req-beta-b-t2",
            {
                "request_id": "req-beta-b-t2",
                "session_key": self.beta_b,
                "tool_name": "Bash",
                "target_summary": "go test ./...",
                "suggested_rule": "Bash(go test:*)",
                "permission_tier": 2,
                "human_only": False,
                "protected_blocked": False,
                "is_safety_check": False,
                "project_id": self.proj_b["id"],
            },
            {"_worker_id": "w-beta-b", "_project_id": self.proj_b["id"], "_permission_tier": 2},
        )

        # GET /api/approvals: Den Lead sees all 3 across projects; Alpha A sees only Project A's 2.
        st, body = self._req("GET", "/api/approvals", headers=self._auth(self.tok_den))
        self.assertEqual(st, 200, body)
        self.assertEqual(body["count"], 3)
        by_id = {a["request_id"]: a for a in body["approvals"]}
        self.assertEqual(by_id["req-alpha-t2"]["project_name"], "WolfePack")
        self.assertEqual(by_id["req-alpha-t2"]["thread_role"], "alpha")

        st, body = self._req("GET", "/api/approvals", headers=self._auth(self.tok_alpha_a))
        self.assertEqual(st, 200, body)
        self.assertEqual({a["request_id"] for a in body["approvals"]}, {"req-alpha-t2", "req-alpha-t3"})

        # Den Lead resolves Project Alpha's Tier-2 approval with allow_for_project!
        st, body = self._req(
            "POST",
            f"/api/sessions/{self.alpha_a.replace(':', '%3A')}/approvals/req-alpha-t2",
            {"action": "allow_for_project", "reason": "Routine test runner for WolfePack"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 200, body)
        self.assertTrue(body["saved"])
        self.assertEqual(worker_a.responses[-1]["allow"], True)

        # Audit log records actor_tier='den_lead', actor_handle='sara', actor_thread_id, reason.
        perms_a = _permissions.load_project_permissions(self.proj_a["id"], projects_dir=self.projects_dir)
        self.assertTrue(any(r["added_by_tier"] == "den_lead" and r["added_by_handle"] == "sara" for r in perms_a["rules"]))
        self.assertTrue(any(a["actor_tier"] == "den_lead" and a["actor_handle"] == "sara" for a in perms_a["audit"]))

        # Tier-3 secret approval: Den Lead gets 403 human_approval_required on allow_once / allow_for_project!
        for act in ("allow_once", "allow_for_project", "allow_save"):
            st, body = self._req(
                "POST",
                f"/api/sessions/{self.alpha_a.replace(':', '%3A')}/approvals/req-alpha-t3",
                {"action": act},
                headers=self._auth(self.tok_den),
            )
            self.assertEqual(st, 403, (act, body))
            self.assertEqual(body["code"], "human_approval_required")

        # Den Lead CAN still deny or escalate Tier-3 with context.
        st, body = self._req(
            "POST",
            f"/api/sessions/{self.alpha_a.replace(':', '%3A')}/approvals/req-alpha-t3",
            {"action": "escalate_to_human", "reason": "Needs CEO decision on .env"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 200, body)
        self.assertTrue(body["escalated"])

        # human_only project mode blocks Den Lead from approving or adding rules.
        _projects.update_project(self.proj_b["id"], {"permission_delegation": {"mode": "human_only"}})
        st, body = self._req(
            "POST",
            f"/api/sessions/{self.beta_b.replace(':', '%3A')}/approvals/req-beta-b-t2",
            {"action": "allow_once"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")

        st, body = self._req(
            "POST",
            f"/api/projects/{self.proj_b['id']}/permissions/rules",
            {"rule": "Bash(go test:*)"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")

        # Den Lead cannot relax a human_only project or mutate model_stack_id directly.
        st, body = self._req(
            "PATCH",
            f"/api/projects/{self.proj_b['id']}",
            {"permission_delegation": {"mode": "beta_delegated"}},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")

        st, body = self._req(
            "PATCH",
            f"/api/projects/{self.proj_a['id']}",
            {"model_stack_id": "neon"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")

        # Den Lead CAN patch safe project config (extra_dirs non-sensitive, presets, description) and propose a stack switch.
        st, body = self._req(
            "PATCH",
            f"/api/projects/{self.proj_a['id']}",
            {
                "description": "Updated by Den Lead",
                "extra_dirs": [{"path": str(self.extra_ok), "mode": "ro"}],
                "permission_delegation": {"mode": "beta_delegated", "presets": ["git-local", "python-dev"]},
            },
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body["project"]["description"], "Updated by Den Lead")

        st, body = self._req(
            "POST",
            f"/api/projects/{self.proj_a['id']}/stack-proposal",
            {"proposed_stack_id": "neon", "rationale": "Claude quota at 92%"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 201, body)
        self.assertEqual(body["proposal"]["proposed_by_alpha"], "sara")

        # Den Lead CANNOT resolve a stack proposal (403 human_approval_required).
        st, body = self._req(
            "POST",
            f"/api/projects/{self.proj_a['id']}/stack-proposal/resolve",
            {"decision": "approve"},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body["code"], "human_approval_required")

    def test_den_virtual_bridge_round_trip(self):
        # Project Alpha A dispatches urgently to #den -> delivers to Den Lead thread!
        st, body = self._req(
            "POST",
            "/api/projects/den/bridge/dispatch",
            {
                "kind": "request",
                "priority": "urgent",
                "subject": "Need Tier-2 rule for pytest",
                "body": "Please approve Bash(pytest:*) for WolfePack.",
            },
            headers=self._auth(self.tok_alpha_a),
        )
        self.assertEqual(st, 202, body)
        brg_id = body["bridge"]["id"]
        self.assertEqual(body["to_thread_id"], self.den_tid)
        self.assertTrue(body["delivered"])
        self.assertEqual(self.delivered_bridge_msgs[-1]["thread_id"], self.den_tid)

        # Den Lead reads #den inbox and replies -> routed back to Alpha A!
        st, body = self._req("GET", "/api/projects/den/bridge/inbox?status=unread", headers=self._auth(self.tok_den))
        self.assertEqual(st, 200, body)
        self.assertEqual(body["unread_count"], 1)

        st, body = self._req(
            "POST",
            f"/api/projects/den/bridge/{brg_id}/reply",
            {"status": "replied", "reply": "Approved and added rule."},
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 200, body)
        self.assertTrue(body["reply_delivered"])
        self.assertEqual(self.delivered_bridge_msgs[-1]["thread_id"], self.alpha_a)

        # Den Lead sends an inbox memo to #wolfepack -> stamped from_project_id='den'.
        st, body = self._req(
            "POST",
            "/api/projects/wolfepack/bridge/inbox",
            {
                "kind": "fyi",
                "priority": "normal",
                "subject": "Cross-project priority shift",
                "body": "Queue #1 is ready for review.",
            },
            headers=self._auth(self.tok_den),
        )
        self.assertEqual(st, 201, body)
        self.assertEqual(body["bridge"]["from_project_id"], "den")
        self.assertEqual(body["bridge"]["from_project_name"], "WolfeDen (Den Lead)")
        self.assertEqual(body["bridge"]["from_alpha_handle"], "sara")


class TestDenLeadDedupStaticAndCss(unittest.TestCase):
    """Static wp-nf3 invariants: markers, gold tokens, parity selectors, TZ rule."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.css = _extract_block(cls.html, _MARKER_CSS, _MARKER_CSS_END)
        cls.helpers = _extract_block(cls.html, _MARKER_HELPERS, _MARKER_HELPERS_END)

    def test_index_html_has_no_bom_and_uses_lf(self):
        raw = INDEX_HTML.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "index.html must not carry a BOM")
        self.assertNotIn(b"\r\n", raw, "index.html must use LF line endings only")

    def test_wp_nf3_marker_pairs_exist_and_are_unique(self):
        for marker, end in ((_MARKER_CSS, _MARKER_CSS_END), (_MARKER_HELPERS, _MARKER_HELPERS_END)):
            self.assertEqual(self.html.count(marker), 1, marker)
            self.assertEqual(self.html.count(end), 1, end)
            start = self.html.index(marker)
            self.assertLess(start, self.html.index(end, start), marker)
        # The dedup helper block lives inside an inline <script> body so the
        # Node harness can extract and run it verbatim.
        self.assertIn(_MARKER_HELPERS, _extract_inline_js(self.html))

    def test_dark_mode_gold_tokens_declared_on_root(self):
        start = self.css.index(":root")
        brace = self.css.index("{", start)
        end = self.css.index("}", brace)
        dark_block = self.css[start:end]
        for token in DEN_LEAD_GOLD_TOKENS:
            self.assertIn(token + ":", dark_block, token)

    def test_light_mode_overrides_cover_all_three_prefixes(self):
        start = self.css.index(':root[data-theme="light"]')
        brace = self.css.index("{", start)
        end = self.css.index("}", brace)
        selector, block = self.css[start:brace], self.css[brace:end]
        for prefix in LIGHT_PREFIXES:
            self.assertIn(prefix, selector, prefix)
        for token in DEN_LEAD_GOLD_TOKENS:
            self.assertIn(token + ":", block, token)

    def test_light_parity_selectors_cover_all_three_prefixes(self):
        parity = (
            ".den-lead-card",
            ".den-lead-card .session-item.den-lead-session-item:hover",
            ".den-lead-card .session-item.den-lead-session-item.active",
            ".den-lead-jump:hover .den-lead-name",
        )
        for sel in parity:
            for prefix in LIGHT_PREFIXES:
                self.assertIn(prefix + " " + sel, self.css, prefix + " " + sel)

    def test_key_css_rules_present_in_wp_nf3_block(self):
        for rule in (
            "border-left: 3px solid var(--den-lead-gold)",
            ".den-lead-card.has-live-thread",
            ".den-lead-gear-btn",
            ".den-lead-role-badge",
            ".tree-children.tier-guide-den-lead",
            ".den-approvals-pill",
        ):
            self.assertIn(rule, self.css, rule)

    def test_timestamp_helper_uses_browser_timezone_not_hardcoded_zone(self):
        # The rendering follows the browser's locale + timezone; no zone is
        # ever hardcoded (America/Los_Angeles, PST, PDT or a timeZone option).
        self.assertIn("Intl.DateTimeFormat", self.helpers)
        self.assertIn('timeZoneName: "short"', self.helpers)
        self.assertNotIn("America/Los_Angeles", self.helpers)
        self.assertNotIn("PST", self.helpers)
        self.assertNotIn("PDT", self.helpers)
        self.assertNotIn('timeZone: "', self.helpers)

    def test_preserved_dom_selectors(self):
        self.assertEqual(self.html.count('id="denLeadCard"'), 1)
        self.assertIn("denLeadCardJumpBtn", self.html)
        self.assertIn("denApprovalsPillBtn", self.html)

    def test_index_html_inline_scripts_pass_node_check(self):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not available")
        js = _extract_inline_js(self.html)
        self.assertTrue(js.strip(), "no inline script bodies found")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runner = pathlib.Path(tmp) / "wp_nf3_inline_check.js"
            runner.write_text(js, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
        self.assertEqual(
            proc.returncode,
            0,
            "node --check failed:\nstdout:\n%s\nstderr:\n%s" % (proc.stdout, proc.stderr),
        )


class TestDenLeadDedupJsHarness(unittest.TestCase):
    """The wp-nf3 helpers, extracted verbatim and exercised in throwaway Node."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.helpers = _extract_block(cls.html, _MARKER_HELPERS, _MARKER_HELPERS_END)

    def _run_js(self, assertions, runner_name):
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not available")
        harness = self.helpers + "\n" + _JS_ASSERT_PRELUDE + "\n" + assertions
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            runner = pathlib.Path(tmp) / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
        self.assertEqual(
            proc.returncode,
            0,
            "%s failed:\nstdout:\n%s\nstderr:\n%s" % (runner_name, proc.stdout, proc.stderr),
        )

    def test_collect_den_lead_match_ids_and_session_matching(self):
        self._run_js("""
const dl = { thread_id: " harness:den-main " };
const sess = { id: "harness:den-main", alias_ids: [" alias:alpha1 ", "", null, undefined, "alias:alpha2"] };
const ids = collectDenLeadMatchIds(dl, sess);
assertEq([...ids].sort(), ["alias:alpha1", "alias:alpha2", "harness:den-main"], "match ids");
assert(!ids.has(""), "empty alias must be ignored");
assert(!ids.has("null") && !ids.has("undefined"), "null/undefined aliases must be ignored");
// Canonical id, alias ids and whitespace all match; unrelated sessions never do.
assertEq(sessionMatchesDenLeadIds({ id: "harness:den-main" }, ids), true, "canonical id");
assertEq(sessionMatchesDenLeadIds({ id: "harness:den-main " }, ids), true, "whitespace-trimmed id");
assertEq(sessionMatchesDenLeadIds({ id: "x", alias_ids: ["alias:alpha2"] }, ids), true, "alias id");
assertEq(sessionMatchesDenLeadIds({ id: "x", alias_ids: [" alias:alpha1 "] }, ids), true, "whitespace alias");
assertEq(sessionMatchesDenLeadIds({ id: "unrelated" }, ids), false, "unrelated");
assertEq(sessionMatchesDenLeadIds({ id: "unrelated", alias_ids: ["other"] }, ids), false, "unrelated alias");
assertEq(sessionMatchesDenLeadIds(null, ids), false, "null session");
assertEq(sessionMatchesDenLeadIds({ id: "harness:den-main" }, new Set()), false, "empty match ids");
assertEq(sessionMatchesDenLeadIds({ id: "harness:den-main" }, null), false, "null match ids");
// thread_id alone, session alone and nothing at all.
assertEq([...collectDenLeadMatchIds({ thread_id: "h:c" }, null)], ["h:c"], "thread_id only");
assertEq([...collectDenLeadMatchIds(null, { id: "h:c", alias_ids: ["h:a"] })].sort(), ["h:a", "h:c"], "session only");
assertEq(collectDenLeadMatchIds(null, null).size, 0, "null args");
assertEq(collectDenLeadMatchIds({}, {}).size, 0, "empty objects");
""", "wp_nf3_match_ids.js")

    def test_find_live_den_lead_session_from_list(self):
        self._run_js("""
const sessions = [
  { id: "h:c1", archived: false },
  { id: "h:c2", alias_ids: ["alias:x"], archived: false },
  { id: "h:arch", archived: true },
];
assertEq(findLiveDenLeadSessionFromList(sessions, { thread_id: "h:c1" }, null), sessions[0], "canonical match");
assertEq(findLiveDenLeadSessionFromList(sessions, { thread_id: " h:c1 " }, null), sessions[0], "whitespace thread id");
assertEq(findLiveDenLeadSessionFromList(sessions, { thread_id: "alias:x" }, null), sessions[1], "alias match");
// An archived session (flag or fn) is never the live one.
assertEq(findLiveDenLeadSessionFromList(sessions, { thread_id: "h:arch" }, null), null, "archived flag");
assertEq(
  findLiveDenLeadSessionFromList(sessions, { thread_id: "h:c1" }, function (s) { return s.id === "h:c1"; }),
  null,
  "isArchivedFn true"
);
assertEq(
  findLiveDenLeadSessionFromList(sessions, { thread_id: "alias:x" }, function (s) {
    return Array.isArray(s.alias_ids) && s.alias_ids.indexOf("alias:x") !== -1;
  }),
  null,
  "isArchivedFn via alias"
);
// Offline (not in the list), null/empty denLead and non-array sessions all yield null.
assertEq(findLiveDenLeadSessionFromList(sessions, { thread_id: "h:missing" }, null), null, "offline thread");
assertEq(findLiveDenLeadSessionFromList(sessions, null, null), null, "null denLead");
assertEq(findLiveDenLeadSessionFromList(sessions, { thread_id: "   " }, null), null, "blank thread id");
assertEq(findLiveDenLeadSessionFromList(sessions, {}, null), null, "denLead without thread_id");
assertEq(findLiveDenLeadSessionFromList(null, { thread_id: "h:c1" }, null), null, "null sessions");
assertEq(findLiveDenLeadSessionFromList("nope", { thread_id: "h:c1" }, null), null, "non-array sessions");
""", "wp_nf3_find_live.js")

    def test_collect_den_lead_subtree_direct_children_and_aliases(self):
        self._run_js("""
const root = { id: "h:root", alias_ids: ["h:root-alias"] };
const sessions = [
  root,
  { id: "h:k1", parent_id: "h:root" },
  { id: "h:k2", parent_id: "h:root-alias" },   // parented by an alias of root
  { id: "h:gc1", parent_id: "h:k1" },          // grandchild under k1
  { id: "h:arch", parent_id: "h:root", archived: true },
  { id: "h:fn-arch", parent_id: "h:root" },
  { id: "h:pin", parent_id: "h:root" },
  { id: "h:unrelated", parent_id: "h:someone-else" },
  { id: "h:noparent", parent_id: "" },
];
const matchIds = new Set(["h:root", "h:root-alias"]);
const res = collectDenLeadSubtree(root, sessions, matchIds, {
  isArchivedFn: function (s) { return s.id === "h:fn-arch"; },
  isPinnedFn: function (s) { return s.id === "h:pin"; },
  maxDepth: 4,
});
assertEq(res.directKids.map(function (s) { return s.id; }).sort(), ["h:k1", "h:k2"],
  "direct children (archived/pinned/fn-arch excluded)");
assertEq((res.childrenMap.get("h:k1") || []).map(function (s) { return s.id; }), ["h:gc1"],
  "grandchild under k1");
assertEq((res.childrenMap.get("h:root-alias") || []).length, 0,
  "alias-parented kid canonicalized under root");
// subtreeIdSet: root ids + match ids + collected descendants; never the excluded ones.
for (const must of ["h:root", "h:root-alias", "h:k1", "h:k2", "h:gc1"]) {
  assert(res.subtreeIdSet.has(must), "subtreeIdSet must contain " + must);
}
for (const mustNot of ["h:arch", "h:fn-arch", "h:pin", "h:unrelated", "h:noparent"]) {
  assert(!res.subtreeIdSet.has(mustNot), "subtreeIdSet must NOT contain " + mustNot);
}
""", "wp_nf3_subtree_direct.js")

    def test_collect_den_lead_subtree_stops_beyond_max_depth(self):
        self._run_js("""
const root = { id: "R" };
const chain = [];
let prev = "R";
for (let i = 1; i <= 6; i++) {
  const id = "C" + i;
  chain.push({ id: id, parent_id: prev });
  prev = id;
}
const sessions = [root].concat(chain);
const matchIds = new Set(["R"]);
function collectedIds(res) {
  const out = [];
  for (const arr of res.childrenMap.values()) for (const s of arr) out.push(s.id);
  return out.sort();
}
// Explicit maxDepth: 4 collects exactly four levels of the chain.
assertEq(collectedIds(collectDenLeadSubtree(root, sessions, matchIds, { maxDepth: 4 })),
  ["C1", "C2", "C3", "C4"], "explicit maxDepth 4");
// The default (opts omitted or missing maxDepth) is also 4.
assertEq(collectedIds(collectDenLeadSubtree(root, sessions, matchIds, {})),
  ["C1", "C2", "C3", "C4"], "default maxDepth 4");
assertEq(collectedIds(collectDenLeadSubtree(root, sessions, matchIds)),
  ["C1", "C2", "C3", "C4"], "no opts at all");
// A non-positive maxDepth falls back to 4.
assertEq(collectedIds(collectDenLeadSubtree(root, sessions, matchIds, { maxDepth: 0 })),
  ["C1", "C2", "C3", "C4"], "non-positive maxDepth falls back to 4");
""", "wp_nf3_subtree_depth.js")

    def test_collect_den_lead_subtree_is_cycle_safe(self):
        self._run_js("""
// A pure two-session cycle that no frontier reaches: terminates, collects nothing.
const rootA = { id: "RA" };
const xa = { id: "XA", parent_id: "XB" };
const xb = { id: "XB", parent_id: "XA" };
const resA = collectDenLeadSubtree(rootA, [rootA, xa, xb], new Set(["RA"]), { maxDepth: 4 });
assertEq(resA.directKids.length, 0, "unreachable cycle collects nothing");
assert(resA.subtreeIdSet.has("RA"), "root always seeded");
assert(!resA.subtreeIdSet.has("XA") && !resA.subtreeIdSet.has("XB"), "cycle members not collected");
// A cycle entered through matchIds: the visited guard must stop the BFS from
// re-collecting the same sessions forever.
const rootB = { id: "RB", alias_ids: ["RA1"] };
const a = { id: "CA", parent_id: "CB" };
const b = { id: "CB", parent_id: "CA" };
const resB = collectDenLeadSubtree(rootB, [rootB, a, b], new Set(["RB", "CA", "CB"]), { maxDepth: 4 });
assertEq(resB.directKids.map(function (s) { return s.id; }).sort(), ["CA", "CB"],
  "cycle members collected exactly once");
for (const arr of resB.childrenMap.values()) {
  assertEq(arr.length, 2, "no duplicate re-collection");
}
""", "wp_nf3_subtree_cycles.js")

    def test_should_deduplicate_den_lead_in_sidebar(self):
        self._run_js("""
const m = new Set(["h:den"]);
const base = { activeProjectId: null, showArchived: false, hasFilter: false, cardDisplayed: true, matchIds: m };
assertEq(shouldDeduplicateDenLeadInSidebar(base), true, "All Projects + live card + match ids");
// wp-06a.9: the card is pinned in every view, so project views dedupe too.
assertEq(shouldDeduplicateDenLeadInSidebar(Object.assign({}, base, { activeProjectId: "p1" })), true, "project view dedupes");
assertEq(shouldDeduplicateDenLeadInSidebar(Object.assign({}, base, { activeProjectId: "p1", showArchived: true })), false, "project + archived view");
assertEq(shouldDeduplicateDenLeadInSidebar(Object.assign({}, base, { activeProjectId: "p1", hasFilter: true })), false, "project + search/filter active");
assertEq(shouldDeduplicateDenLeadInSidebar(Object.assign({}, base, { activeProjectId: "p1", cardDisplayed: false })), false, "project + card not showing live thread");
assertEq(shouldDeduplicateDenLeadInSidebar(Object.assign({}, base, { showArchived: true })), false, "archived view");
assertEq(shouldDeduplicateDenLeadInSidebar(Object.assign({}, base, { hasFilter: true })), false, "search/filter active");
assertEq(shouldDeduplicateDenLeadInSidebar(Object.assign({}, base, { cardDisplayed: false })), false, "card not showing live thread");
assertEq(shouldDeduplicateDenLeadInSidebar(Object.assign({}, base, { matchIds: new Set() })), false, "empty match ids");
assertEq(shouldDeduplicateDenLeadInSidebar(Object.assign({}, base, { matchIds: null })), false, "null match ids");
assertEq(shouldDeduplicateDenLeadInSidebar({}), false, "empty opts");
assertEq(shouldDeduplicateDenLeadInSidebar(), false, "no opts at all");
""", "wp_nf3_should_dedup.js")

    def test_format_den_lead_local_timestamp(self):
        self._run_js("""
const out = formatDenLeadLocalTimestamp("2026-12-20T10:30:00Z");
assert(typeof out === "string", "must return a string");
assert(out.length > 0, "a valid ISO-8601 UTC timestamp must render");
assert(out.includes("2026"), "primary date+time+tz formatter must include year (not fall back to time-only): " + out);
assert(/\\d{1,2}:\\d{2}/.test(out), "primary formatter must include HH:MM time: " + out);
const out2 = formatDenLeadLocalTimestamp("2025-07-04T18:15:00Z");
assert(out2.includes("2025"), "cached formatter must render subsequent dates: " + out2);
// The rendering follows the runtime locale/timezone (no zone is hardcoded).
assertEq(formatDenLeadLocalTimestamp(""), "", "empty string");
assertEq(formatDenLeadLocalTimestamp(null), "", "null");
assertEq(formatDenLeadLocalTimestamp(undefined), "", "undefined");
assertEq(formatDenLeadLocalTimestamp("not-a-date"), "", "invalid date");
""", "wp_nf3_timestamp.js")


try:
    from playwright.sync_api import sync_playwright
except Exception:
    sync_playwright = None

_PW_BROWSER_MISSING = None  # cached result of _playwright_browser_missing()


def _playwright_browser_missing() -> bool:
    """True only when the headless chromium executable itself is not installed.

    Sandboxed runs can have the playwright package but no browser download
    (``playwright install``), so launch raises "Executable doesn't exist ...
    chrome-headless-shell.exe". Probe once (result cached): a successful probe
    launch is closed again immediately; ONLY the missing-executable error
    counts as unavailable, so any other launch failure still surfaces as a
    real test error instead of a silent skip.
    """
    global _PW_BROWSER_MISSING
    if _PW_BROWSER_MISSING is None:
        if sync_playwright is None:
            _PW_BROWSER_MISSING = False
        else:
            try:
                with sync_playwright() as pw:
                    pw.chromium.launch(headless=True).close()
                _PW_BROWSER_MISSING = False
            except Exception as exc:
                _PW_BROWSER_MISSING = "Executable doesn't exist" in str(exc)
    return _PW_BROWSER_MISSING


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestDenLeadPlaywrightE2E(_HermeticDenLeadMixin, unittest.TestCase):
    def setUp(self):
        # Skip before anything starts: a failed launch inside setUp would leak
        # the playwright greenlet loop into the next test (sync-API-in-asyncio
        # error) since tearDown never runs after a setUp failure.
        if _playwright_browser_missing():
            self.skipTest("chromium headless shell not installed (run `playwright install`)")
        super().setUp()
        self.proj_a, _ = _projects.create_project({
            "name": "WolfePack",
            "slug": "wolfepack",
            "root_cwd": str(self.repo_a),
            "lead_alpha_handle": "torin",
        })
        self.alpha_a = self._seed_harness(
            "e2e-alpha-a", role="alpha", status="done", cwd=self.repo_a, project_id=self.proj_a["id"], label="Torin"
        )
        self.den_tid = self._seed_harness(
            "e2e-sara-den", role="den_lead", status="done", cwd=self.repo_a, label="Sara · Den Lead"
        )
        _projects.set_project_lead_seat(self.proj_a["id"], lead_alpha_handle="torin", lead_thread_id=self.alpha_a)
        self.pw = sync_playwright().start()
        self.browser = self.pw.chromium.launch(headless=True)
        self.context = self.browser.new_context(viewport={"width": 1366, "height": 900})
        self.page = self.context.new_page()
        self.console_errors = []
        self.page.on(
            "pageerror",
            lambda exc: self.console_errors.append(str(exc)),
        )

    def tearDown(self):
        try:
            self.context.close()
            self.browser.close()
            self.pw.stop()
        finally:
            super().tearDown()

    def _goto(self):
        self.page.goto(f"http://127.0.0.1:{self.port}/", wait_until="domcontentloaded")
        self.page.wait_for_selector("#denLeadCard", state="visible", timeout=10000)

    def _sidebar_item_sel(self, tid):
        return '#sessionList .session-item[data-id=%s]' % json.dumps(tid)

    def _wait_sidebar_count(self, tid, n, timeout=8000):
        self.page.wait_for_function(
            "(args) => document.querySelectorAll(args.sel).length === args.n",
            arg={"sel": self._sidebar_item_sel(tid), "n": int(n)},
            timeout=timeout,
        )

    def test_den_lead_settings_binding_card_approvals_and_den_autocomplete(self):
        # Seed a pending Tier-2 approval on Project A's Alpha thread so Global Approvals pill renders.
        _server._APPROVALS.add(
            self.alpha_a,
            "req-e2e-t2",
            {
                "request_id": "req-e2e-t2",
                "session_key": self.alpha_a,
                "tool_name": "Bash",
                "target_summary": "python -m unittest tests/test_den_lead.py",
                "suggested_rule": "Bash(python -m unittest:*)",
                "permission_tier": 2,
                "human_only": False,
                "protected_blocked": False,
                "is_safety_check": False,
                "project_id": self.proj_a["id"],
            },
            {"_worker_id": "w-e2e", "_project_id": self.proj_a["id"], "_permission_tier": 2},
        )
        self._goto()

        # 1. Open Settings -> Den Lead card, bind @sara + live Den Lead thread, and save.
        self.page.click('.nav-tab[data-view="settings"]')
        self.page.wait_for_selector("#sec-den-lead", state="visible", timeout=10000)
        self.page.select_option("#dlAlphaSelect", "sara")
        self.page.select_option("#dlThreadSelect", self.den_tid)
        self.page.click("#dlSaveBtn")
        self.page.wait_for_function(
            "() => (document.getElementById('dlStatusText')?.textContent || '').includes('Saved')",
            timeout=10000,
        )
        dl_disk = _projects.load_den_lead()
        self.assertEqual(dl_disk["alpha_handle"], "sara")
        self.assertEqual(dl_disk["thread_id"], self.den_tid)

        # 2. Switch back to Threads (All Projects): pinned Den Lead card shows Sara + Approvals badge.
        self.page.click('.nav-tab[data-view="threads"]')
        self.page.wait_for_selector("#denLeadCardJumpBtn", state="visible", timeout=10000)
        self.assertIn("Sara", self.page.locator("#denLeadCard").inner_text())
        self.assertTrue(self.page.locator("#railApprovalsBadge").is_visible())
        self.assertEqual(self.page.locator("#railApprovalsBadge").inner_text().strip(), "1")

        # Clicking Den Lead card focuses Sara's thread while keeping All Projects active!
        self.page.click("#denLeadCardJumpBtn")
        self.page.wait_for_function(
            "() => document.getElementById('railAllProjectsBtn')?.classList.contains('active')",
            timeout=5000,
        )
        self.assertTrue(self.page.locator("#denLeadCard").is_visible())

        # Clicking Approvals pill opens the Global Approvals drawer showing the Project Alpha Tier-2 item.
        self.page.click("#denApprovalsPillBtn")
        self.page.wait_for_selector("#globalApprovalsDrawer.open", state="visible", timeout=10000)
        ga_text = self.page.locator("#globalApprovalsBody").inner_text()
        self.assertIn("WolfePack", ga_text)
        self.assertIn("Tier 2", ga_text)
        self.page.click("#closeGlobalApprovalsBtn")
        self.page.wait_for_selector("#globalApprovalsDrawer.open", state="detached", timeout=5000)

        # 3. Composer '#den' autocomplete shows #den at the top and sends a real memo to #den inbox.
        reply_input = self.page.locator("#replyInput")
        reply_input.wait_for(state="visible", timeout=10000)
        reply_input.click()
        reply_input.fill("#")
        ac = self.page.locator("#composerAutocomplete")
        ac.wait_for(state="visible", timeout=10000)
        first_item = ac.locator(".composer-ac-item").first
        self.assertIn("#den", first_item.inner_text())
        self.assertIn("Sara", first_item.inner_text())
        first_item.dispatch_event("mousedown")
        self.page.wait_for_selector("#composerBridgeStrip.open", state="visible", timeout=10000)
        self.assertIn("#den", self.page.locator("#composerBridgeStrip").inner_text())

        reply_input.fill("E2E Escalation\nNeed cross-project signoff.")
        self.page.click("#replySend")
        self.page.wait_for_selector("#composerBridgeStrip.open", state="detached", timeout=10000)
        self.page.wait_for_function(
            "() => (document.getElementById('composerStatus')?.textContent || '').includes('#den')",
            timeout=10000,
        )
        self.assertEqual(_bridge.unread_inbox_count("den"), 1)

        # 4. Offline saved Den Lead thread preserves '(saved)' option in Settings selector.
        ghost_tid = "harness:e2e-offline-den-lead"
        _projects.update_den_lead({"thread_id": ghost_tid})
        self._goto()
        self.page.click('.nav-tab[data-view="settings"]')
        self.page.wait_for_selector("#sec-den-lead", state="visible", timeout=10000)
        self.assertEqual(self.page.locator("#dlThreadSelect").input_value(), ghost_tid)
        opt_text = self.page.locator(f'#dlThreadSelect option[value="{ghost_tid}"]').inner_text()
        self.assertIn("(saved)", opt_text)

        self.assertEqual(self.console_errors, [], f"Unexpected page errors: {self.console_errors}")

    def test_den_lead_pinned_standard_card_subtree_and_dedup(self):
        # Seed: bind @sara to the live Den Lead thread, add a child Pup under it
        # and an unrelated active Beta, then send an unread #den memo and stage a
        # pending Tier-2 approval so the pinned card renders its full chrome.
        _projects.update_den_lead({"alpha_handle": "sara", "thread_id": self.den_tid, "model_stack_id": "neon"})
        self.den_pup_tid = self._seed_harness(
            "e2e-den-pup", role="pup", status="done", cwd=self.repo_a,
            label="Den Scout Pup", parent_id=self.den_tid,
        )
        self.other_tid = self._seed_harness(
            "e2e-other-beta", role="beta", status="done", cwd=self.repo_a, label="Other Active Thread",
        )
        # wp-06a.9: a Den Lead child Pup that belongs to Project A. In the
        # project view the pinned card renders it inside its subtree, so the
        # sidebar must dedupe it out there too.
        self.proj_den_pup_tid = self._seed_harness(
            "e2e-den-proj-pup", role="pup", status="done", cwd=self.repo_a,
            project_id=self.proj_a["id"], label="Den Project Pup", parent_id=self.den_tid,
        )
        tok_alpha_a = _server._issue_thread_token(
            self.alpha_a, project_id=self.proj_a["id"], tier="alpha", alpha_handle="torin"
        )
        st, body = self._req(
            "POST",
            "/api/projects/den/bridge/dispatch",
            {
                "kind": "request",
                "priority": "urgent",
                "subject": "Dedup E2E memo",
                "body": "Seeding the unread #den inbox for the pinned-card dedup run.",
            },
            headers=self._auth(tok_alpha_a),
        )
        self.assertEqual(st, 202, body)
        self.assertEqual(_bridge.unread_inbox_count("den"), 1)
        _server._APPROVALS.add(
            self.alpha_a,
            "req-e2e-dedup-t2",
            {
                "request_id": "req-e2e-dedup-t2",
                "session_key": self.alpha_a,
                "tool_name": "Bash",
                "target_summary": "python -m pytest tests/test_den_lead.py",
                "suggested_rule": "Bash(python -m pytest:*)",
                "permission_tier": 2,
                "human_only": False,
                "protected_blocked": False,
                "is_safety_check": False,
                "project_id": self.proj_a["id"],
            },
            {"_worker_id": "w-e2e-dedup", "_project_id": self.proj_a["id"], "_permission_tier": 2},
        )

        self._goto()
        card = self.page.locator("#denLeadCard")
        # The card first renders before sessions load; wait for the live-thread
        # pass (fetchSessions re-renders the card) before asserting on it.
        self.page.wait_for_function(
            "() => { const c = document.getElementById('denLeadCard');"
            " return c && c.classList.contains('has-live-thread'); }",
            timeout=10000,
        )

        # 1. The live thread renders as the standard session card in the slot.
        jump = self.page.locator("#denLeadCardJumpBtn")
        jump.wait_for(state="visible", timeout=10000)
        self.assertEqual(jump.get_attribute("data-id"), self.den_tid)
        self.assertTrue(jump.evaluate("el => el.classList.contains('session-item')"))
        self.assertTrue(jump.evaluate("el => el.classList.contains('den-lead-session-item')"))

        # 2. The gold crown replaces the generic Alpha pill on the card row.
        #    (.den-lead-crown renders uppercase via CSS, so compare case-insensitively.)
        crown = jump.locator(".den-lead-crown.den-lead-role-badge")
        self.assertEqual(crown.count(), 1)
        self.assertIn("den lead", crown.inner_text().lower())
        self.assertEqual(jump.locator(".role-alpha").count(), 0)

        # 3. Unread #den badge, approvals pill and settings gear all survive.
        inbox = card.locator(".den-lead-inbox-badge")
        self.assertEqual(inbox.count(), 1)
        self.assertIn("#den 1", inbox.inner_text())
        pill = self.page.locator("#denApprovalsPillBtn")
        pill.wait_for(state="visible", timeout=10000)
        self.assertIn("Approvals (1)", pill.inner_text())
        gear = card.locator('[data-den-lead-action="settings"]')
        self.assertEqual(gear.count(), 1)
        self.assertTrue(gear.is_visible())

        # 4. The child Pup subtree renders inside the card and toggles cleanly.
        pup_sel = ".session-item[data-id=%s]" % json.dumps(self.den_pup_tid)
        child_box = card.locator(".tree-children.tier-guide-den-lead")
        self.assertEqual(child_box.count(), 1)
        pup = child_box.locator(pup_sel)
        self.assertEqual(pup.count(), 1)
        self.assertTrue(pup.is_visible())
        self.assertIn("Den Scout Pup", pup.inner_text())
        tog = card.locator(".tree-toggle")
        self.assertEqual(tog.count(), 1)
        tog.click()
        child_box.wait_for(state="detached", timeout=5000)
        tog = card.locator(".tree-toggle")
        self.assertEqual(tog.count(), 1)
        tog.click()
        child_box = card.locator(".tree-children.tier-guide-den-lead")
        child_box.wait_for(state="attached", timeout=5000)
        self.assertEqual(child_box.locator(pup_sel).count(), 1)

        # 5. Dedup: the Den Lead row and its Pups are gone from #sessionList
        #    while the unrelated Beta stays visible.
        self._wait_sidebar_count(self.other_tid, 1)
        self.assertEqual(self.page.locator(self._sidebar_item_sel(self.den_tid)).count(), 0)
        self.assertEqual(self.page.locator(self._sidebar_item_sel(self.den_pup_tid)).count(), 0)
        self.assertEqual(self.page.locator(self._sidebar_item_sel(self.proj_den_pup_tid)).count(), 0)
        self.assertEqual(self.page.locator(self._sidebar_item_sel(self.other_tid)).count(), 1)

        # 6. wp-06a.9: project view — the card stays pinned at the top of the
        #    sidebar, the Den Lead subtree stays deduped out of the tree, and
        #    clicking the card row focuses the seat without leaving the view.
        rail_tile = self.page.locator('[data-rail-project=%s]' % json.dumps(self.proj_a["id"]))
        rail_tile.click()
        self.page.wait_for_function(
            "() => { const b = document.getElementById('railAllProjectsBtn');"
            " return b && !b.classList.contains('active'); }",
            timeout=5000,
        )
        self.assertTrue(card.is_visible())
        self.page.wait_for_function(
            "() => { const c = document.getElementById('denLeadCard');"
            " return c && c.classList.contains('has-live-thread'); }",
            timeout=5000,
        )
        self.assertEqual(self.page.locator(self._sidebar_item_sel(self.den_tid)).count(), 0)
        self.assertEqual(self.page.locator(self._sidebar_item_sel(self.proj_den_pup_tid)).count(), 0)
        self._wait_sidebar_count(self.alpha_a, 1)
        self.page.click("#denLeadCardJumpBtn")
        self.page.wait_for_function(
            "() => { const b = document.getElementById('denLeadCardJumpBtn');"
            " return b && b.classList.contains('active'); }",
            timeout=8000,
        )
        # The project view is still active: no jump back to All Projects.
        self.page.wait_for_function(
            "() => { const b = document.getElementById('railAllProjectsBtn');"
            " return b && !b.classList.contains('active'); }",
            timeout=5000,
        )
        # Return to All Projects for the remaining steps.
        self.page.click("#railAllProjectsBtn")
        self._wait_sidebar_count(self.other_tid, 1)

        # 7. Pinning the seat server-side must not resurrect it in the sidebar.
        enc_den = self.den_tid.replace(":", "%3A")
        st, body = self._req("POST", "/api/sessions/%s/pin" % enc_den, {"pinned": True})
        self.assertEqual(st, 200, body)
        self._goto()
        self.page.wait_for_function(
            "() => { const c = document.getElementById('denLeadCard');"
            " return c && c.classList.contains('has-live-thread'); }",
            timeout=10000,
        )
        self._wait_sidebar_count(self.other_tid, 1)
        self.assertEqual(self.page.locator(self._sidebar_item_sel(self.den_tid)).count(), 0)
        self.assertEqual(self.page.locator(self._sidebar_item_sel(self.den_pup_tid)).count(), 0)

        # 8. Sidebar search keeps the row visible; clearing it dedups again.
        search = self.page.locator("#searchInput")
        search.fill("Sara")
        self._wait_sidebar_count(self.den_tid, 1)
        search.fill("")
        self._wait_sidebar_count(self.other_tid, 1)
        self.assertEqual(self.page.locator(self._sidebar_item_sel(self.den_tid)).count(), 0)

        # 9. Archiving the seat flips the card to the offline fallback, and the
        #    Archived view keeps the thread visible.
        st, body = self._req("POST", "/api/sessions/%s/archive" % enc_den, {"archived": True})
        self.assertEqual(st, 200, body)
        self._goto()
        self.page.wait_for_function(
            "() => { const c = document.getElementById('denLeadCard');"
            " return c && c.classList.contains('is-offline-fallback'); }",
            timeout=10000,
        )
        self.assertNotIn("has-live-thread", card.get_attribute("class") or "")
        self.page.click("#archiveFilterBtn")
        self._wait_sidebar_count(self.den_tid, 1)

        # 10. Unassigning Den Lead + clearing approvals -> the classic Unassigned card.
        _projects.update_den_lead({"alpha_handle": None, "thread_id": None})
        with _server._APPROVALS._lock:
            _server._APPROVALS._by_session.clear()
            _server._APPROVALS._in_flight.clear()
        self._goto()
        self.page.wait_for_function(
            "() => (document.getElementById('denLeadCard')?.textContent || '').includes('Unassigned')",
            timeout=10000,
        )

        # 11. No unexpected page errors across the whole run.
        self.assertEqual(self.console_errors, [], f"Unexpected page errors: {self.console_errors}")


if __name__ == "__main__":
    unittest.main()
