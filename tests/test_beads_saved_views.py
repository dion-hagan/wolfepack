"""Hermetic verification suite for wp-e3l.30: Tasks Page Saved Views.

Covers:
1. Backend persistence & REST API (``saved_views.py`` + ``server.py``):
   - Sandbox isolation (never touches live ``~/.wolfepack/``).
   - Atomic JSON persistence (no leftover ``.tmp`` files), mtime cache reload,
     ISO-8601 UTC ``Z`` timestamps, and ``<50ms`` GET response time.
   - Scope isolation (``project`` vs ``global``) across multiple projects.
   - Full CRUD (``GET/POST/PATCH/DELETE /api/beads/views``) and validation
     errors (empty/overlong name, control chars, invalid scope/state,
     case-insensitive duplicate name -> 409, unknown ID -> 404).
2. Static hygiene & pure JS unit tests (``packages/wolfeden/js/beads-saved-views.js``):
   - UTF-8 without BOM, LF line endings, ``node --check`` on module + inline
     ``index.html`` scripts, and HTTP serving of ``/js/beads-saved-views.js``.
   - Node.js unit tests for ``normalizeViewState``, ``statesEqual``,
     ``summarizeViewState``, and ``readActiveViewId``/``writeActiveViewId``.
3. Living Guide sync:
   - ``GET /api/guide/content`` exposes the ``Saved Views`` glossary & FAQ
     entries, and ``guide.html`` documents Saved Views in the Tasks section.
4. Full-stack Playwright Chromium Dark & Light E2E:
   - Create ``P0 - Initiative`` (Board + P0 + Group by Initiative), switch away
     to ``All Tasks`` and back in 1 click, modify filter + ``Update View``,
     inline Rename, reload persistence, non-blocking inline Delete (zero
     browser ``alert``/``confirm``/``prompt``), WCAG AA contrast check,
     single-row desktop toolbar check, and iPad/mobile zero-overflow check.
"""

from __future__ import annotations

import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import (  # noqa: E402
    install_test_sandbox,
    is_under_live_home_state,
    launch_chromium_hermetic,
)

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import fleet_planner as _fleet_planner  # noqa: E402
import projects as _projects  # noqa: E402
import saved_views as _saved_views  # noqa: E402
import server as _server  # noqa: E402
from tests.test_beads_timeline_ui import (  # noqa: E402
    CONTRAST_CHECK_JS,
    FAKE_BD_SCRIPT,
    _ORIG_LIST_BEADS,
    _extract_inline_scripts,
    _iso_utc,
)
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
SAVED_VIEWS_JS = WOLFEDEN_DIR / "js" / "beads-saved-views.js"
NODE_AVAILABLE = shutil.which("node") is not None

TRANSIENT_CONSOLE_ERROR_MARKERS = (
    "net::ERR_CONNECTION_FAILED",
    "net::ERR_CONNECTION_RESET",
    "net::ERR_ABORTED",
    "net::ERR_INCOMPLETE_CHUNKED_ENCODING",
    "net::ERR_NETWORK_CHANGED",
)


def _real_console_errors(console_errors: list[str]) -> list[str]:
    return [
        entry
        for entry in console_errors
        if not (
            "Failed to load resource" in entry
            and any(marker in entry for marker in TRANSIENT_CONSOLE_ERROR_MARKERS)
        )
    ]


def _build_seeded_beads() -> list[dict]:
    now = datetime.datetime.now(datetime.timezone.utc)
    return [
        {
            "id": "wp-init-alpha",
            "title": "Alpha Launch",
            "issue_type": "epic",
            "status": "open",
            "priority": 0,
            "labels": ["initiative"],
            "created_at": _iso_utc(now - datetime.timedelta(days=5)),
            "updated_at": _iso_utc(now - datetime.timedelta(hours=1)),
        },
        {
            "id": "wp-a-p0",
            "title": "Alpha P0 Blocker Fix",
            "issue_type": "bug",
            "status": "open",
            "priority": 0,
            "parent": "wp-init-alpha",
            "estimated_minutes": 25,
            "created_at": _iso_utc(now - datetime.timedelta(hours=4)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=30)),
        },
        {
            "id": "wp-a-p2",
            "title": "Alpha P2 Polish",
            "issue_type": "task",
            "status": "open",
            "priority": 2,
            "parent": "wp-init-alpha",
            "estimated_minutes": 20,
            "created_at": _iso_utc(now - datetime.timedelta(hours=3)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=20)),
        },
        {
            "id": "wp-init-beta",
            "title": "Beta Ops",
            "issue_type": "epic",
            "status": "open",
            "priority": 0,
            "labels": ["initiative"],
            "created_at": _iso_utc(now - datetime.timedelta(days=4)),
            "updated_at": _iso_utc(now - datetime.timedelta(hours=1)),
        },
        {
            "id": "wp-b-p0",
            "title": "Beta P0 Failover Guard",
            "issue_type": "feature",
            "status": "in_progress",
            "priority": 0,
            "parent": "wp-init-beta",
            "estimated_minutes": 30,
            "created_at": _iso_utc(now - datetime.timedelta(hours=2)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=10)),
        },
        {
            "id": "wp-b-p1",
            "title": "Beta P1 Telemetry",
            "issue_type": "task",
            "status": "open",
            "priority": 1,
            "parent": "wp-init-beta",
            "estimated_minutes": 15,
            "created_at": _iso_utc(now - datetime.timedelta(hours=2)),
            "updated_at": _iso_utc(now - datetime.timedelta(minutes=5)),
        },
    ]


class _SavedViewsHermeticMixin(_HermeticE2EServerMixin):
    """Hermetic server mixin with isolated saved views store + fake bd CLI."""

    def setUp(self):
        self._setup_hermetic_server()
        self.views_store_path = self.root / ".wolfepack" / "beads-saved-views.json"
        self._patch(_saved_views, "DEFAULT_SAVED_VIEWS_PATH", self.views_store_path)
        _saved_views.clear_saved_views_cache()

        self.seeded_beads = _build_seeded_beads()
        self.fake_bd_path = self.root / "fake_bd.py"
        self.fake_bd_path.write_text(FAKE_BD_SCRIPT, encoding="utf-8", newline="\n")
        self.fake_bd_data_path = self.root / "fake_bd_data.json"
        self._write_json(self.fake_bd_data_path, self.seeded_beads)

        for key, value in (
            ("WOLFEPACK_BD_BIN", str(self.fake_bd_path)),
            ("FAKE_BD_DATA_FILE", str(self.fake_bd_data_path)),
            ("WOLFEPACK_BEADS_SAVED_VIEWS_FILE", str(self.views_store_path)),
        ):
            old = os.environ.get(key)

            def _restore(key=key, old=old):
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old

            self._stack.callback(_restore)
            os.environ[key] = value

        self._patch(_beads_store.BeadsClient, "list_beads", _ORIG_LIST_BEADS)
        self._patch(_server, "_list_beads_for_fleet", lambda *a, **kw: list(self.seeded_beads))
        self._patch(
            _server,
            "_get_providers_cached",
            lambda *a, **kw: {
                "providers": {"claude": {"available": True, "label": "Claude"}},
                "models": [],
            },
        )
        self._patch(
            _fleet_planner.FleetPlannerService,
            "get_eta_context",
            lambda self_fp, *, demo_mode=False: {
                "speed_factor": 1.0,
                "saturation_factor": 1.0,
                "model_speed_factor": 1.0,
                "active_betas": 1,
                "active_basalt_pups": 0,
                "basalt_slot_cap": 2,
                "basalt_online": True,
                "allow_openrouter_spillover": False,
                "beta_parallelism": 2,
                "current_betas": 2,
                "default_what_if_betas": 3,
                "max_what_if_betas": 12,
                "computed_at": _iso_utc(datetime.datetime.now(datetime.timezone.utc)),
            },
        )
        _beads_store.clear_beads_read_cache()
        self._clear_all_caches()

    def tearDown(self):
        _saved_views.clear_saved_views_cache()
        _beads_store.clear_beads_read_cache()
        super().tearDown()

    def _api(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict]:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req_headers: dict[str, str] = {}
        if data is not None:
            req_headers["Content-Type"] = "application/json"
        if headers is not None:
            req_headers.update(headers)
        else:
            req_headers[_server.HUMAN_SESSION_HEADER] = _server.get_human_session_token()
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=req_headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class TestSavedViewsBackendAPI(_SavedViewsHermeticMixin, unittest.TestCase):
    """Backend CRUD, atomic persistence, scope isolation, validation & Guide sync."""

    def test_sandbox_isolation(self):
        self.assertFalse(
            is_under_live_home_state(_saved_views.DEFAULT_SAVED_VIEWS_PATH),
            "DEFAULT_SAVED_VIEWS_PATH must be redirected out of live ~/.wolfepack/",
        )
        env_path = os.environ.get(_saved_views.ENV_SAVED_VIEWS_FILE, "")
        self.assertTrue(env_path, f"{_saved_views.ENV_SAVED_VIEWS_FILE} must be set in test env")
        self.assertFalse(
            is_under_live_home_state(env_path),
            f"{_saved_views.ENV_SAVED_VIEWS_FILE} must be redirected out of live ~/.wolfepack/",
        )

    def test_caller_fencing_pup_den_lead_and_project_scope(self):
        den_lead_path = self.root / ".wolfepack" / "den-lead.json"
        self.assertFalse(is_under_live_home_state(den_lead_path))
        self._patch(_projects, "DEN_LEAD_PATH", den_lead_path)
        _projects.update_den_lead(
            {"alpha_handle": "sara", "thread_id": "harness:den-lead"},
            den_lead_path=den_lead_path,
        )

        def _auth(
            thread_id: str,
            *,
            project_id: str | None,
            tier: str,
            alpha_handle: str | None = None,
        ) -> dict[str, str]:
            tok = _server._issue_thread_token(
                thread_id, project_id=project_id, tier=tier, alpha_handle=alpha_handle
            )
            return {"Authorization": f"Bearer {tok}"}

        pup_hdrs = _auth("harness:pup-a", project_id="proj-a", tier="pup")
        den_hdrs = _auth(
            "harness:den-lead", project_id=None, tier="den_lead", alpha_handle="sara"
        )
        alpha_a_hdrs = _auth("harness:alpha-a", project_id="proj-a", tier="alpha")
        orphan_hdrs = _auth("harness:alpha-orphan", project_id="", tier="alpha")

        # Seed as human: proj-a, proj-b, and global views
        st, created_a = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Proj A View", "scope": "project", "project_id": "proj-a"},
        )
        self.assertEqual(st, 201, created_a)
        v_a_id = created_a["view"]["id"]

        st, created_b = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Proj B View", "scope": "project", "project_id": "proj-b"},
        )
        self.assertEqual(st, 201, created_b)
        v_b_id = created_b["view"]["id"]

        st, created_g = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Global View", "scope": "global"},
        )
        self.assertEqual(st, 201, created_g)
        v_g_id = created_g["view"]["id"]

        # Pup: read-only inside own project (+ global), fenced elsewhere
        st, body = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Pup Try", "scope": "project", "project_id": "proj-a"},
            headers=pup_hdrs,
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "pup_forbidden")

        st, body = self._api(
            "PATCH", f"/api/beads/views/{v_a_id}", {"name": "Pup Patch"}, headers=pup_hdrs
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "pup_forbidden")

        st, body = self._api("DELETE", f"/api/beads/views/{v_a_id}", headers=pup_hdrs)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "pup_forbidden")

        st, body = self._api("GET", "/api/beads/views?project_id=proj-a", headers=pup_hdrs)
        self.assertEqual(st, 200, body)
        pup_ids = {v["id"] for v in body["views"]}
        self.assertEqual(pup_ids, {v_a_id, v_g_id})

        st, body = self._api("GET", "/api/beads/views?project_id=proj-b", headers=pup_hdrs)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api("GET", "/api/beads/views?include_all=1", headers=pup_hdrs)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        # Den Lead: read-all, zero mutations
        st, body = self._api("GET", "/api/beads/views?include_all=1", headers=den_hdrs)
        self.assertEqual(st, 200, body)
        self.assertEqual({v["id"] for v in body["views"]}, {v_a_id, v_b_id, v_g_id})

        st, body = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Den Try", "scope": "global"},
            headers=den_hdrs,
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "den_lead_read_only")

        st, body = self._api(
            "PATCH", f"/api/beads/views/{v_a_id}", {"name": "Den Patch"}, headers=den_hdrs
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "den_lead_read_only")

        st, body = self._api("DELETE", f"/api/beads/views/{v_a_id}", headers=den_hdrs)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "den_lead_read_only")

        # Project-A Alpha: denied on global and proj-b, allowed inside proj-a
        st, body = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Alpha Global", "scope": "global"},
            headers=alpha_a_hdrs,
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Alpha Proj B", "scope": "project", "project_id": "proj-b"},
            headers=alpha_a_hdrs,
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api(
            "PATCH", f"/api/beads/views/{v_b_id}", {"name": "Cross Patch"}, headers=alpha_a_hdrs
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api(
            "PATCH", f"/api/beads/views/{v_g_id}", {"name": "Global Patch"}, headers=alpha_a_hdrs
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api("DELETE", f"/api/beads/views/{v_b_id}", headers=alpha_a_hdrs)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api("DELETE", f"/api/beads/views/{v_g_id}", headers=alpha_a_hdrs)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api("GET", "/api/beads/views?project_id=proj-b", headers=alpha_a_hdrs)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api("GET", "/api/beads/views?include_all=1", headers=alpha_a_hdrs)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        # Alpha-A creates, fails to re-scope, renames, and deletes its own proj-a view
        st, body = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Alpha Own View"},
            headers=alpha_a_hdrs,
        )
        self.assertEqual(st, 201, body)
        own_id = body["view"]["id"]
        self.assertEqual(body["view"]["scope"], "project")
        self.assertEqual(body["view"]["project_id"], "proj-a")

        st, body = self._api(
            "PATCH", f"/api/beads/views/{own_id}", {"scope": "global"}, headers=alpha_a_hdrs
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api(
            "PATCH", f"/api/beads/views/{own_id}", {"project_id": "proj-b"}, headers=alpha_a_hdrs
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api(
            "PATCH", f"/api/beads/views/{own_id}", {"name": "Alpha Own Renamed"}, headers=alpha_a_hdrs
        )
        self.assertEqual(st, 200, body)
        self.assertEqual(body["view"]["name"], "Alpha Own Renamed")

        st, body = self._api("DELETE", f"/api/beads/views/{own_id}", headers=alpha_a_hdrs)
        self.assertEqual(st, 200, body)
        self.assertTrue(body["deleted"])

        # Orphan agent (project_id=""): denied on reads and writes
        st, body = self._api("GET", "/api/beads/views?project_id=proj-a", headers=orphan_hdrs)
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        st, body = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Orphan View"},
            headers=orphan_hdrs,
        )
        self.assertEqual(st, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

    def test_crud_scope_isolation_atomic_persistence_and_latency(self):
        st, data = self._api("GET", "/api/beads/views?project_id=proj-a")
        self.assertEqual(st, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["views"], [])

        # Create project-a view
        st, created_a = self._api(
            "POST",
            "/api/beads/views",
            {
                "name": "P0 - Initiative",
                "scope": "project",
                "project_id": "proj-a",
                "state": {
                    "view_mode": "board",
                    "priority": "0",
                    "group_by": "initiative",
                    "sort_by": "priority",
                    "sort_dir": "asc",
                    "search": "alpha",
                },
            },
        )
        self.assertEqual(st, 201)
        v_a = created_a["view"]
        self.assertTrue(v_a["id"].startswith("bv_"))
        self.assertEqual(v_a["name"], "P0 - Initiative")
        self.assertEqual(v_a["scope"], "project")
        self.assertEqual(v_a["project_id"], "proj-a")
        self.assertTrue(v_a["created_at"].endswith("Z"))
        self.assertTrue(v_a["updated_at"].endswith("Z"))
        self.assertEqual(v_a["state"]["view_mode"], "board")
        self.assertEqual(v_a["state"]["priority"], "0")
        self.assertEqual(v_a["state"]["group_by"], "initiative")
        self.assertEqual(v_a["state"]["search"], "alpha")

        # Create project-b view with the SAME name (allowed in different project scope)
        st, created_b = self._api(
            "POST",
            "/api/beads/views",
            {
                "name": "P0 - Initiative",
                "scope": "project",
                "project_id": "proj-b",
                "state": {"view_mode": "dag", "priority": "0"},
            },
        )
        self.assertEqual(st, 201)
        v_b = created_b["view"]

        # Create global view
        st, created_g = self._api(
            "POST",
            "/api/beads/views",
            {
                "name": "Portfolio Critical",
                "scope": "global",
                "state": {"view_mode": "timeline", "priority": "0", "group_by": "initiative"},
            },
        )
        self.assertEqual(st, 201)
        v_g = created_g["view"]
        self.assertEqual(v_g["scope"], "global")
        self.assertEqual(v_g["project_id"], "")

        # Verify atomic file on disk and zero leftover temp files
        self.assertTrue(self.views_store_path.is_file())
        leftover_tmps = list(self.views_store_path.parent.glob(".beads-saved-views-*.tmp"))
        self.assertEqual(leftover_tmps, [])

        # Clear read cache to prove disk persistence
        _saved_views.clear_saved_views_cache()

        # Scope isolation checks + <50ms latency check
        t0 = time.perf_counter()
        st, list_a = self._api("GET", "/api/beads/views?project_id=proj-a")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(st, 200)
        self.assertLess(elapsed_ms, 50.0, f"GET /api/beads/views took {elapsed_ms:.1f}ms (>50ms)")
        self.assertEqual([v["id"] for v in list_a["views"]], [v_a["id"], v_g["id"]])

        st, list_b = self._api("GET", "/api/beads/views?project_id=proj-b")
        self.assertEqual(st, 200)
        self.assertEqual([v["id"] for v in list_b["views"]], [v_b["id"], v_g["id"]])

        st, list_global = self._api("GET", "/api/beads/views")
        self.assertEqual(st, 200)
        self.assertEqual([v["id"] for v in list_global["views"]], [v_g["id"]])

        # PATCH rename + state update
        st, patched = self._api(
            "PATCH",
            f"/api/beads/views/{v_a['id']}",
            {
                "name": "P0 - Renamed",
                "state": {"view_mode": "timeline", "priority": "1", "group_by": "none", "sort_by": "updated"},
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(patched["view"]["name"], "P0 - Renamed")
        self.assertEqual(patched["view"]["state"]["priority"], "1")
        self.assertEqual(patched["view"]["state"]["sort_by"], "updated")
        self.assertEqual(patched["view"]["state"]["sort_dir"], "desc")

        # DELETE
        st, deleted = self._api("DELETE", f"/api/beads/views/{v_a['id']}")
        self.assertEqual(st, 200)
        self.assertTrue(deleted["deleted"])
        self.assertEqual(deleted["id"], v_a["id"])

        # Second DELETE -> 404
        st, missing = self._api("DELETE", f"/api/beads/views/{v_a['id']}")
        self.assertEqual(st, 404)
        self.assertFalse(missing["ok"])

        # Confirm gone after cache clear
        _saved_views.clear_saved_views_cache()
        st, after_del = self._api("GET", "/api/beads/views?project_id=proj-a")
        self.assertEqual(st, 200)
        self.assertEqual([v["id"] for v in after_del["views"]], [v_g["id"]])

    def test_validation_and_duplicate_errors(self):
        # Empty name
        st, err = self._api("POST", "/api/beads/views", {"name": "   ", "scope": "global"})
        self.assertEqual(st, 400)
        self.assertFalse(err["ok"])

        # Too long name
        st, _ = self._api("POST", "/api/beads/views", {"name": "x" * 81, "scope": "global"})
        self.assertEqual(st, 400)

        # Control characters in name
        st, _ = self._api("POST", "/api/beads/views", {"name": "bad\nname", "scope": "global"})
        self.assertEqual(st, 400)

        # Invalid scope
        st, _ = self._api("POST", "/api/beads/views", {"name": "Test", "scope": "workspace"})
        self.assertEqual(st, 400)

        # Project scope missing project_id or __all__
        st, _ = self._api("POST", "/api/beads/views", {"name": "Test", "scope": "project"})
        self.assertEqual(st, 400)
        st, _ = self._api(
            "POST", "/api/beads/views", {"name": "Test", "scope": "project", "project_id": "__all__"}
        )
        self.assertEqual(st, 400)

        # Invalid state fields
        st, _ = self._api("POST", "/api/beads/views", {"name": "Test", "scope": "global", "state": "nope"})
        self.assertEqual(st, 400)
        st, _ = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Test", "scope": "global", "state": {"view_mode": "3d-cube"}},
        )
        self.assertEqual(st, 400)
        st, _ = self._api(
            "POST",
            "/api/beads/views",
            {"name": "Test", "scope": "global", "state": {"priority": "9"}},
        )
        self.assertEqual(st, 400)

        # Duplicate name in same scope (case-insensitive) -> 409
        st, first = self._api("POST", "/api/beads/views", {"name": "P0 Triage", "scope": "global"})
        self.assertEqual(st, 201)
        st, dup = self._api("POST", "/api/beads/views", {"name": "p0 triage", "scope": "global"})
        self.assertEqual(st, 409)
        self.assertEqual(dup.get("code"), "duplicate_view_name")

        # Create second global view and verify duplicate rename -> 409
        st, second = self._api("POST", "/api/beads/views", {"name": "P1 Queue", "scope": "global"})
        self.assertEqual(st, 201)
        st, dup_patch = self._api("PATCH", f"/api/beads/views/{second['view']['id']}", {"name": "P0 TRIAGE"})
        self.assertEqual(st, 409)
        self.assertEqual(dup_patch.get("code"), "duplicate_view_name")

        # Empty PATCH -> 400, unknown ID -> 404
        st, _ = self._api("PATCH", f"/api/beads/views/{first['view']['id']}", {})
        self.assertEqual(st, 400)
        st, _ = self._api("PATCH", "/api/beads/views/bv_missing_123", {"name": "New"})
        self.assertEqual(st, 404)

    def test_guide_content_and_static_js_route(self):
        # /js/beads-saved-views.js served cleanly
        with urllib.request.urlopen(f"{self.base_url}/js/beads-saved-views.js", timeout=15) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("application/javascript", resp.headers.get("Content-Type", ""))
            body = resp.read().decode("utf-8")
            self.assertIn("WolfeDenSavedViews", body)

        # Living Guide sync: /api/guide/content includes Saved Views in glossary and FAQ
        st, guide_data = self._api("GET", "/api/guide/content")
        self.assertEqual(st, 200)
        glossary_terms = [
            str(t.get("term", "")).lower()
            for t in guide_data.get("glossary", {}).get("terms", [])
            if isinstance(t, dict)
        ]
        self.assertTrue(
            any("saved view" in t for t in glossary_terms),
            f"Saved Views missing from glossary: {glossary_terms}",
        )
        faq_qs = [
            str(f.get("question", "")).lower()
            for f in guide_data.get("faq", {}).get("entries", [])
            if isinstance(f, dict)
        ]
        self.assertTrue(
            any("saved" in q or "filter/sort/group" in q for q in faq_qs),
            f"Saved Views FAQ missing from /api/guide/content: {faq_qs}",
        )
        self.assertIn("Saved Views", GUIDE_HTML.read_text(encoding="utf-8"))


@unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
class TestSavedViewsJSStaticAndUnit(unittest.TestCase):
    """Static hygiene, node --check, and pure JS helper unit tests."""

    def test_utf8_no_bom_lf_and_node_check(self):
        for path in (SAVED_VIEWS_JS, INDEX_HTML):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

        proc_mod = subprocess.run(
            ["node", "--check", str(SAVED_VIEWS_JS)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc_mod.returncode, 0, f"node --check failed:\n{proc_mod.stderr}")

        inline_js = _extract_inline_scripts(INDEX_HTML.read_text(encoding="utf-8"))
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", newline="\n", delete=False) as tf:
            tf.write(inline_js)
            tmp_path = pathlib.Path(tf.name)
        try:
            proc_idx = subprocess.run(
                ["node", "--check", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc_idx.returncode, 0, f"index.html inline JS syntax error:\n{proc_idx.stderr}")
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_js_pure_helpers(self):
        script = f"""
const assert = require("assert");
const sv = require({json.dumps(str(SAVED_VIEWS_JS))});

const s1 = sv.normalizeViewState({{
  layout: "kanban",
  priority: "P0",
  groupByInitiative: true,
  sort: {{ key: "updated" }},
  search: "  alpha  ",
}});
assert.strictEqual(s1.view_mode, "board");
assert.strictEqual(s1.priority, "0");
assert.strictEqual(s1.group_by, "initiative");
assert.strictEqual(s1.sort_by, "updated");
assert.strictEqual(s1.sort_dir, "desc");
assert.strictEqual(s1.search, "alpha");

assert.strictEqual(sv.statesEqual(s1, {{
  view_mode: "board",
  priority: "0",
  group_by: "initiative",
  sort_by: "updated",
  sort_dir: "desc",
  search: "alpha",
}}), true);
assert.strictEqual(sv.statesEqual(s1, Object.assign({{}}, s1, {{ priority: "1" }})), false);

const summary = sv.summarizeViewState(s1);
assert.ok(summary.includes("Board"), summary);
assert.ok(summary.includes("P0"), summary);
assert.ok(summary.includes("Group by Initiative"), summary);

const mem = new Map();
const storage = {{
  getItem: (k) => mem.has(k) ? mem.get(k) : null,
  setItem: (k, v) => mem.set(k, String(v)),
  removeItem: (k) => mem.delete(k),
}};
assert.strictEqual(sv.readActiveViewId("proj-1", storage), "");
sv.writeActiveViewId("proj-1", "bv_abc", storage);
assert.strictEqual(sv.readActiveViewId("proj-1", storage), "bv_abc");
sv.writeActiveViewId("proj-1", "", storage);
assert.strictEqual(sv.readActiveViewId("proj-1", storage), "");
console.log("OK");
"""
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc.returncode, 0, f"Node unit test failed:\n{proc.stderr}\n{proc.stdout}")
        self.assertIn("OK", proc.stdout)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestSavedViewsPlaywrightE2E(_SavedViewsHermeticMixin, unittest.TestCase):
    """Full-stack Dark + Light Playwright E2E for Tasks Saved Views."""

    def _run_theme_e2e(self, theme: str):
        console_errors: list[str] = []
        page_errors: list[str] = []
        bad_responses: list[str] = []
        dialogs: list[str] = []

        with sync_playwright() as p:
            browser = launch_chromium_hermetic(p, headless=True)
            context = browser.new_context(viewport={"width": 1440, "height": 900})
            page = context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "response",
                lambda res: bad_responses.append(f"{res.status} {res.url}")
                if res.status >= 400
                else None,
            )
            page.on("dialog", lambda d: (dialogs.append(f"{d.type}:{d.message}"), d.dismiss()))

            page.add_init_script(
                f"try {{ localStorage.setItem('wolfeden_theme', {json.dumps(theme)}); }} catch (_) {{}}"
            )
            page.goto(self.base_url, wait_until="load", timeout=30000)
            page.wait_for_selector("#sessionList", state="visible", timeout=20000)

            # wp-06a.22: #beadsSavedViewsBar and #beadsLayoutTabs are Power-tier
            # controls hidden under the Standard default; Power User keeps them
            # visible for the saved-views walkthrough.
            page.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")

            def _open_tasks():
                page.evaluate(
                    """() => {
                        const cmd = document.querySelector('#navTabs [data-view="command"]');
                        if (cmd) cmd.click();
                        const t = document.querySelector('#commandSidebar [data-view="tasks"]');
                        if (t) t.click();
                    }"""
                )
                page.wait_for_selector("#beadsSavedViewsBar", state="visible", timeout=20000)
                page.wait_for_selector(
                    '#beadsInitPills .beads-init-pill[data-epic-filter="wp-init-alpha"]',
                    state="attached",
                    timeout=20000,
                )

            _open_tasks()
            # Wait for seeded beads to finish rendering
            page.wait_for_function(
                "() => document.querySelectorAll('#beadsTimelineView [data-bead-id], #beadsKanbanBoard [data-bead-id]').length >= 4",
                timeout=15000,
            )

            # Verify desktop single-row Saved Views bar & toolbar + zero horizontal overflow
            layout_check = page.evaluate("""() => {
              const bar = document.getElementById('beadsSavedViewsBar');
              const tb = document.getElementById('beadsToolbar');
              return {
                barHeight: bar ? bar.getBoundingClientRect().height : 0,
                tbHeight: tb ? tb.getBoundingClientRect().height : 0,
                overflowX: document.documentElement.scrollWidth > window.innerWidth + 2,
              };
            }""")
            self.assertFalse(layout_check["overflowX"], f"[{theme}] horizontal overflow on desktop")
            self.assertLessEqual(
                layout_check["barHeight"], 54, f"[{theme}] saved views bar wrapped: {layout_check}"
            )
            self.assertLessEqual(
                layout_check["tbHeight"], 60, f"[{theme}] tasks toolbar wrapped: {layout_check}"
            )

            # Configure: Board layout + Priority P0 + Group by Initiative
            page.locator('#beadsLayoutTabs .beads-layout-tab[data-beads-layout="board"]').click()
            page.locator("#beadsFilterBtn").click()
            page.wait_for_selector("#beadsFilterPopover:not([hidden])", timeout=5000)
            page.locator("#beadsPriorityFilter").select_option("0")
            page.locator("#beadsGroupByInitBtn").click()
            # Close filter popover
            page.locator("#beadsFilterBtn").click()

            # Verify only the 2 P0 tasks are visible and grouped by initiative
            visible_p0 = page.evaluate("""() => Array.from(
              document.querySelectorAll('#beadsKanbanBoard .bead-card[data-bead-id]')
            ).map(el => el.getAttribute('data-bead-id')).sort()""")
            self.assertEqual(visible_p0, ["wp-a-p0", "wp-b-p0"])
            grp_headers = page.locator("#beadsKanbanBoard .beads-init-group").count()
            self.assertGreaterEqual(grp_headers, 2, "Expected cards grouped under initiatives")

            # 1. Create Saved View 'P0 - Initiative'
            page.locator("#beadsSaveViewBtn").click()
            page.wait_for_selector("#beadsSaveViewPopover:not([hidden])", timeout=5000)
            preview_txt = page.locator("#beadsSaveViewPreview").inner_text()
            self.assertIn("Board", preview_txt)
            self.assertIn("P0", preview_txt)
            self.assertIn("Group by Initiative", preview_txt)

            page.locator("#beadsSaveViewNameInput").fill("P0 - Initiative")
            page.locator("#beadsSaveViewSubmitBtn").click()
            page.wait_for_selector("#beadsSaveViewPopover[hidden]", state="attached", timeout=5000)

            pill = page.locator('#beadsSavedViewsList .beads-sv-pill.active:has-text("P0 - Initiative")')
            self.assertEqual(pill.count(), 1)
            self.assertTrue(page.locator("#beadsSavedViewModifiedBadge").is_hidden())

            # 2. Switch away to 'All Tasks' & verify reset
            page.locator('#beadsSavedViewsList [data-saved-view-id="__default__"]').click()
            self.assertEqual(page.locator("#beadsPriorityFilter").input_value(), "")
            self.assertEqual(page.locator("#beadsGroupByInitBtn").get_attribute("aria-pressed"), "false")
            all_cards = page.evaluate("""() => Array.from(
              document.querySelectorAll('#beadsTimelineView [data-bead-id]')
            ).length""")
            self.assertGreaterEqual(all_cards, 4)

            # 3. Switch back to 'P0 - Initiative' in 1 click & verify exact restoration
            page.locator('#beadsSavedViewsList .beads-sv-select-btn:has-text("P0 - Initiative")').click()
            self.assertEqual(page.locator("#beadsPriorityFilter").input_value(), "0")
            self.assertEqual(page.locator("#beadsGroupByInitBtn").get_attribute("aria-pressed"), "true")
            self.assertTrue(
                page.locator('#beadsLayoutTabs .beads-layout-tab[data-beads-layout="board"]').evaluate(
                    "el => el.classList.contains('active')"
                )
            )
            restored_ids = page.evaluate("""() => Array.from(
              document.querySelectorAll('#beadsKanbanBoard .bead-card[data-bead-id]')
            ).map(el => el.getAttribute('data-bead-id')).sort()""")
            self.assertEqual(restored_ids, ["wp-a-p0", "wp-b-p0"])

            # 4. Modify filter -> Modified indicator + Update View -> overwrite
            page.locator("#beadsSearchInput").fill("Alpha")
            page.wait_for_selector("#beadsSavedViewModifiedBadge:not([hidden])", timeout=5000)
            page.wait_for_selector("#beadsUpdateSavedViewBtn:not([hidden])", timeout=5000)

            # Check WCAG AA contrast on Saved Views bar while Modified + Update View are visible
            contrast_selectors = [
                "#beadsSavedViewsBar .beads-sv-label",
                "#beadsSavedViewsBar .beads-sv-default-pill",
                "#beadsSavedViewsBar .beads-sv-pill.active .beads-sv-select-btn",
                "#beadsSavedViewModifiedBadge",
                "#beadsUpdateSavedViewBtn",
                "#beadsSaveViewBtn",
            ]
            contrast_payload = page.evaluate(CONTRAST_CHECK_JS, contrast_selectors)
            self.assertEqual(
                contrast_payload.get("missing"),
                [],
                f"[{theme}] missing contrast targets: {contrast_payload}",
            )
            for sel, ratio in (contrast_payload.get("results") or {}).items():
                self.assertGreaterEqual(
                    ratio,
                    4.5,
                    f"[{theme}] WCAG AA contrast failed on {sel}: {ratio:.2f}",
                )

            page.locator("#beadsUpdateSavedViewBtn").click()
            page.wait_for_selector("#beadsSavedViewModifiedBadge[hidden]", state="attached", timeout=5000)
            self.assertTrue(page.locator("#beadsUpdateSavedViewBtn").is_hidden())

            # 5. Inline Rename -> 'P0 - Alpha Focus'
            page.locator('#beadsSavedViewsList .beads-sv-pill.active [data-sv-action="rename"]').click()
            page.wait_for_selector("#beadsInlineRenameInput", timeout=5000)
            page.locator("#beadsInlineRenameInput").fill("P0 - Alpha Focus")
            page.locator("#beadsInlineRenameInput").press("Enter")
            page.wait_for_selector(
                '#beadsSavedViewsList .beads-sv-pill.active:has-text("P0 - Alpha Focus")',
                timeout=5000,
            )

            # 6. Reload persistence
            page.reload(wait_until="load", timeout=30000)
            page.wait_for_selector("#sessionList", state="visible", timeout=20000)
            _open_tasks()
            page.wait_for_selector(
                '#beadsSavedViewsList .beads-sv-pill.active:has-text("P0 - Alpha Focus")',
                timeout=15000,
            )
            page.wait_for_function(
                "() => document.getElementById('beadsSearchInput')?.value === 'Alpha' && document.getElementById('beadsPriorityFilter')?.value === '0'",
                timeout=15000,
            )
            reloaded_ids = page.evaluate("""() => Array.from(
              document.querySelectorAll('#beadsKanbanBoard .bead-card[data-bead-id]')
            ).map(el => el.getAttribute('data-bead-id')).sort()""")
            self.assertEqual(reloaded_ids, ["wp-a-p0"])

            # Responsive checks on iPad & Mobile (zero horizontal overflow)
            for vp_name, vp in (("ipad", {"width": 1024, "height": 768}), ("mobile", {"width": 390, "height": 844})):
                page.set_viewport_size(vp)
                overflow = page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth + 2")
                self.assertFalse(overflow, f"[{theme}] horizontal overflow on {vp_name}")
            page.set_viewport_size({"width": 1440, "height": 900})

            # 7. Non-blocking Inline Delete
            page.locator('#beadsSavedViewsList .beads-sv-pill.active [data-sv-action="delete"]').click()
            page.wait_for_selector("#beadsSavedViewDeleteConfirm:not([hidden])", timeout=5000)
            page.locator("#beadsConfirmDeleteViewBtn").click()
            page.wait_for_selector("#beadsSavedViewDeleteConfirm[hidden]", state="attached", timeout=5000)
            self.assertEqual(
                page.locator('#beadsSavedViewsList .beads-sv-pill:has-text("P0 - Alpha Focus")').count(),
                0,
            )

            browser.close()

        self.assertEqual(dialogs, [], f"[{theme}] unexpected browser dialog(s): {dialogs}")
        self.assertEqual(page_errors, [], f"[{theme}] pageerror(s): {page_errors}")
        self.assertEqual(
            _real_console_errors(console_errors),
            [],
            f"[{theme}] console error(s): {_real_console_errors(console_errors)}",
        )
        self.assertEqual(bad_responses, [], f"[{theme}] HTTP >= 400 response(s): {bad_responses}")

    def test_saved_views_e2e_dark(self):
        self._run_theme_e2e("dark")

    def test_saved_views_e2e_light(self):
        self._run_theme_e2e("light")


if __name__ == "__main__":
    unittest.main()
