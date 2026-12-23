"""Hermetic verification suite for wp-06a.17 Phase 2: Beads Lane taxonomy.

Covers:
1. Pure Lane derivation (``packages/wolfeden/lanes.py``): lane order from the
   Domain Alpha roster + lead mirror, per-Lane rollups, ``pct_complete``,
   ``initiative_ids``, the zero-drop ``Unassigned / Cross-Lane`` fallback,
   epic inheritance, display-name assignee matching, explicit ``lane:`` labels,
   empty and legacy (lead-only) projects, the delegation path guard, and the
   exact public lane schema (internal ``_keys`` never leak).
2. ``GET /api/beads/lanes`` HTTP contract on the hermetic temp-dir server:
   200 payload shape + zero-drop bead map, 400 missing project, 401 no
   credentials, 403 cross-project agent fencing, 404 unknown project, and the
   ``/api/beads`` list route still served (route-ordering guard).
3. Static hygiene + live serving: UTF-8 no BOM, LF line endings, ``node
   --check``, ``GET /js/beads-lanes.js`` and ``GET /css/beads-lanes.css``,
   the thin index.html hooks, zero DOM loss of the pre-existing /tasks
   controls, and Living Guide term sync (glossary <-> guide-app.js fallback).
4. Pure Node.js unit tests for every exported helper of js/beads-lanes.js:
   XSS escaping, the avatar URL allow-list, stale-selection normalization,
   storage round-trips with empty/throwing stores, and the two-pass lane
   filter (kept tasks re-anchor their epic rows).
5. CSS theme invariants: token-only colors (zero hex/rgba/hsl literals),
   ``color-mix(in srgb, var(...))`` tints, 40px touch minimum, mobile scroll
   row, and JS-generated class names all styled.
6. Strict Monolith Freeze PASS on the working diff plus the wp-06a.17 hard
   gates (index.html net <= +35, server.py net <= +30).

Everything server-backed runs on an isolated temp-dir sandbox
(``tests/_isolation.py`` + ``_InitiativesBarHermeticMixin``); no live
WolfeDen state is touched and no temp files are left behind.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import sys
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
import lanes as _lanes  # noqa: E402
import server as _server  # noqa: E402
from tests.test_collapsible_initiatives_bar import (  # noqa: E402
    _InitiativesBarHermeticMixin,
)

INDEX_HTML = WOLFEDEN_DIR / "index.html"
LANES_PY = WOLFEDEN_DIR / "lanes.py"
LANES_JS = WOLFEDEN_DIR / "js" / "beads-lanes.js"
LANES_CSS = WOLFEDEN_DIR / "css" / "beads-lanes.css"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"
FAQ_MD = ROOT / "docs" / "faq.md"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"

NODE_AVAILABLE = shutil.which("node") is not None

# Hard gates from the wp-06a.17 brief (stricter than the repo's +80/+120).
INDEX_HTML_NET_BUDGET = 35
SERVER_PY_NET_BUDGET = 30

# --- Lane fixture: two Domain Alpha seats (nova/ui, atlas/backend) + the
# --- legacy lead mirror (sara), seven beads spanning every assignment pass.

_ALPHAS = [
    {"handle": "nova", "name": "Nova"},
    {"handle": "atlas", "name": "Atlas"},
    {"handle": "sara", "name": "Sara"},
]

_TS = "2026-12-20T09:00:00Z"


def _lane_project_fixture(repo_dir) -> dict:
    """The projects.json manifest row for proj_lanes (primary pack roster)."""
    return {
        "id": "proj_lanes",
        "slug": "lanes",
        "name": "Lanes Repo",
        "cwd": str(repo_dir),
        "root_cwd": str(repo_dir),
        "lead_alpha_handle": "sara",
        "status": "active",
        "primary_pack_id": "pack_main",
        "packs": [
            {
                "id": "pack_main",
                "slug": "main",
                "name": "Main Pack",
                "lead_alpha_handle": "sara",
                "domain_alphas": [
                    {
                        "handle": "nova",
                        "domain": "ui",
                        "label_affinity": ["ui", "frontend"],
                        "labels": [],
                        "role": "beta",
                    },
                    {
                        "handle": "atlas",
                        "domain": "backend",
                        "label_affinity": ["backend", "api"],
                        "labels": ["api"],
                        "role": "beta",
                    },
                ],
            },
        ],
    }


def _build_lane_beads() -> list:
    """Seven beads: explicit lane label, affinity label, assignee handle/name,
    epic inheritance, an initiative-label-only task, and a signal-less task."""
    return [
        {
            "id": "wp-ui-epic",
            "title": "UI Refresh",
            "issue_type": "epic",
            "status": "open",
            "priority": 1,
            "labels": ["initiative", "lane:ui"],
            "created_at": _TS,
            "updated_at": _TS,
        },
        {
            "id": "wp-ui-1",
            "title": "Lane bar",
            "issue_type": "task",
            "status": "in_progress",
            "priority": 1,
            "parent": "wp-ui-epic",
            "created_at": _TS,
            "updated_at": _TS,
        },
        {
            "id": "wp-ui-2",
            "title": "Lane pills",
            "issue_type": "task",
            "status": "closed",
            "priority": 2,
            "parent": "wp-ui-epic",
            "created_at": _TS,
            "updated_at": _TS,
        },
        {
            "id": "wp-be-1",
            "title": "Lanes route",
            "issue_type": "task",
            "status": "open",
            "priority": 1,
            "labels": ["api"],
            "assignee": "atlas",
            "created_at": _TS,
            "updated_at": _TS,
        },
        {
            "id": "wp-be-2",
            "title": "Bead map",
            "issue_type": "task",
            "status": "blocked",
            "priority": 2,
            "assignee": "Atlas",
            "created_at": _TS,
            "updated_at": _TS,
        },
        {
            "id": "wp-solo-1",
            "title": "Loose task",
            "issue_type": "task",
            "status": "open",
            "priority": 3,
            "created_at": _TS,
            "updated_at": _TS,
        },
        {
            "id": "wp-ghost-1",
            "title": "Ghost runner",
            "issue_type": "task",
            "status": "open",
            "priority": 3,
            "labels": ["initiative:ghost-run"],
            "created_at": _TS,
            "updated_at": _TS,
        },
    ]


LANE_BEADS = _build_lane_beads()

# Raw hand-built dict (bypasses load-time normalization): the uncovered lead
# mirror "sara" keeps its own lane beside the two roster seats.
EXPECTED_LANE_ORDER = ["alpha:nova", "alpha:atlas", "alpha:sara", "unassigned"]
# Through the real projects.json load, wp-bl9.3 normalization mirrors the
# primary Pack's default seat (nova) onto the project lead_alpha_handle
# (projects.py), so the lead mirror is covered by the nova seat and deduped.
HTTP_LANE_ORDER = ["alpha:nova", "alpha:atlas", "unassigned"]
EXPECTED_BEAD_LANES = {
    "wp-ui-epic": "alpha:nova",   # explicit lane:ui label
    "wp-ui-1": "alpha:nova",      # epic inheritance (pass 4)
    "wp-ui-2": "alpha:nova",      # epic inheritance (pass 4)
    "wp-be-1": "alpha:atlas",     # 'api' label affinity + assignee handle
    "wp-be-2": "alpha:atlas",     # assignee display name "Atlas" (pass 3)
    "wp-solo-1": "unassigned",    # zero-drop fallback
    "wp-ghost-1": "unassigned",   # initiative label is not a lane signal
}
EXPECTED_LANE_COUNTS = {
    "alpha:nova": {
        "total": 2, "open": 0, "in_progress": 1, "blocked": 0, "closed": 1, "pct": 50,
    },
    "alpha:atlas": {
        "total": 2, "open": 1, "in_progress": 0, "blocked": 1, "closed": 0, "pct": 0,
    },
    "alpha:sara": {
        "total": 0, "open": 0, "in_progress": 0, "blocked": 0, "closed": 0, "pct": 0,
    },
    "unassigned": {
        "total": 2, "open": 2, "in_progress": 0, "blocked": 0, "closed": 0, "pct": 0,
    },
}
LANE_SCHEMA_KEYS = {
    "id", "name", "domain", "alpha_handle", "alpha_name", "alpha_avatar",
    "initiative_ids", "total_beads", "open_beads", "in_progress_beads",
    "blocked_beads", "closed_beads", "pct_complete",
}


def _python_executable() -> str:
    """Prefer sys.executable; fall back to PATH resolution (Gate0-safe)."""
    if sys.executable and pathlib.Path(sys.executable).is_file():
        return sys.executable
    for name in ("python", "python3", "py"):
        found = shutil.which(name)
        if found and pathlib.Path(found).is_file():
            return found
    return sys.executable or "python"


# ---------------------------------------------------------------------------
# 1. Pure derivation
# ---------------------------------------------------------------------------


class _GuardHandler:
    """Raises if the delegation guard touches the handler it should not own."""

    def _resolve_beads_context(self, *args, **kwargs):
        raise AssertionError("guard must short-circuit before context resolution")

    def _json(self, *args, **kwargs):
        raise AssertionError("guard must not send a response for foreign paths")


class TestLanesPureDerivation(unittest.TestCase):
    """lanes.py derivation without a server (no I/O beyond seat enumeration)."""

    def _project(self, repo_dir="/tmp/lanes-repo"):
        return _lane_project_fixture(repo_dir)

    def test_lane_order_from_roster_plus_lead_mirror(self):
        lanes, bead_map = _lanes.derive_lanes(
            self._project(), LANE_BEADS, alphas=_ALPHAS
        )
        self.assertEqual([lane["id"] for lane in lanes], EXPECTED_LANE_ORDER)
        self.assertEqual(bead_map, EXPECTED_BEAD_LANES)

    def test_per_lane_rollups_and_pct_complete(self):
        lanes, _ = _lanes.derive_lanes(self._project(), LANE_BEADS, alphas=_ALPHAS)
        by_id = {lane["id"]: lane for lane in lanes}
        for lane_id, want in EXPECTED_LANE_COUNTS.items():
            lane = by_id[lane_id]
            self.assertEqual(lane["total_beads"], want["total"], lane_id)
            self.assertEqual(lane["open_beads"], want["open"], lane_id)
            self.assertEqual(lane["in_progress_beads"], want["in_progress"], lane_id)
            self.assertEqual(lane["blocked_beads"], want["blocked"], lane_id)
            self.assertEqual(lane["closed_beads"], want["closed"], lane_id)
            self.assertEqual(lane["pct_complete"], want["pct"], lane_id)

    def test_epics_are_initiatives_not_rollup_rows(self):
        lanes, _ = _lanes.derive_lanes(self._project(), LANE_BEADS, alphas=_ALPHAS)
        by_id = {lane["id"]: lane for lane in lanes}
        # nova owns 2 tasks + 1 epic row; the epic contributes initiative_ids only.
        self.assertEqual(by_id["alpha:nova"]["total_beads"], 2)
        self.assertEqual(by_id["alpha:nova"]["initiative_ids"], ["wp-ui-epic"])
        # The unassigned lane keeps the initiative-label reference of its task.
        self.assertEqual(by_id["unassigned"]["initiative_ids"], ["initiative:ghost-run"])
        self.assertEqual(by_id["unassigned"]["name"], "Unassigned / Cross-Lane")
        self.assertEqual(by_id["unassigned"]["alpha_handle"], "")

    def test_lane_schema_exact_keys_and_names(self):
        lanes, _ = _lanes.derive_lanes(self._project(), LANE_BEADS, alphas=_ALPHAS)
        for lane in lanes:
            self.assertEqual(set(lane.keys()), LANE_SCHEMA_KEYS, lane["id"])
        by_id = {lane["id"]: lane for lane in lanes}
        self.assertEqual(by_id["alpha:nova"]["name"], "ui")
        self.assertEqual(by_id["alpha:nova"]["domain"], "ui")
        self.assertEqual(by_id["alpha:nova"]["alpha_handle"], "nova")
        self.assertEqual(by_id["alpha:nova"]["alpha_name"], "Nova")
        self.assertEqual(by_id["alpha:atlas"]["alpha_name"], "Atlas")
        # No avatars without an avatar_exists probe.
        self.assertTrue(all(lane["alpha_avatar"] == "" for lane in lanes))

    def test_avatar_url_only_when_probe_says_exists(self):
        lanes, _ = _lanes.derive_lanes(
            self._project(),
            LANE_BEADS,
            alphas=_ALPHAS,
            avatar_exists=lambda handle: handle == "nova",
        )
        by_id = {lane["id"]: lane for lane in lanes}
        self.assertEqual(by_id["alpha:nova"]["alpha_avatar"], "/api/alphas/nova/avatar")
        self.assertEqual(by_id["alpha:atlas"]["alpha_avatar"], "")
        self.assertEqual(by_id["unassigned"]["alpha_avatar"], "")

    def test_zero_drop_fallback_covers_every_bead(self):
        _, bead_map = _lanes.derive_lanes(self._project(), LANE_BEADS, alphas=_ALPHAS)
        self.assertEqual(set(bead_map), {bead["id"] for bead in LANE_BEADS})

    def test_empty_project_yields_only_unassigned(self):
        lanes, bead_map = _lanes.derive_lanes({"id": "p2"}, [])
        self.assertEqual([lane["id"] for lane in lanes], ["unassigned"])
        self.assertEqual(bead_map, {})
        payload = _lanes.build_lanes_payload({"id": "p2"}, [], project_id="p2")
        self.assertEqual(payload["counts"], {"lanes": 1, "mapped_beads": 0})
        self.assertEqual(payload["unassigned_lane_id"], "unassigned")
        self.assertTrue(payload["ok"])

    def test_legacy_lead_only_project(self):
        project = {"id": "p3", "lead_alpha_handle": "sara"}
        beads = [
            {"id": "x-1", "status": "open", "assignee": "sara"},
            {"id": "x-2", "status": "open"},
        ]
        lanes, bead_map = _lanes.derive_lanes(project, beads, alphas=_ALPHAS)
        self.assertEqual([lane["id"] for lane in lanes], ["alpha:sara", "unassigned"])
        self.assertEqual(bead_map, {"x-1": "alpha:sara", "x-2": "unassigned"})

    def test_bead_id_and_label_readers_are_lenient(self):
        self.assertEqual(_lanes.bead_id({"bead_id": " b-1 "}), "b-1")
        self.assertEqual(_lanes.bead_id({"issue_id": "b-2"}), "b-2")
        self.assertEqual(_lanes.bead_id({}), "")
        self.assertEqual(_lanes.bead_labels({"labels": "ui, backend"}), ["ui", "backend"])
        self.assertEqual(_lanes.bead_labels({"labels": ["ui", ""]}), ["ui"])
        self.assertEqual(_lanes.bead_labels({}), [])
        self.assertEqual(_lanes.safe_lane_suffix("@Nova"), "nova")
        self.assertEqual(_lanes.lane_id_for_handle("nova"), "alpha:nova")
        self.assertEqual(_lanes.lane_id_for_handle("..."), "")
        self.assertEqual(_lanes.status_bucket("done"), "closed")
        self.assertEqual(_lanes.status_bucket("started"), "in_progress")
        self.assertEqual(_lanes.status_bucket(None), "open")

    def test_delegation_guard_ignores_foreign_paths(self):
        handler = _GuardHandler()
        self.assertIs(
            _lanes.handle_get_lanes(handler, "/api/beads", ["api", "beads"], {}, srv=None),
            False,
        )
        self.assertIs(
            _lanes.handle_get_lanes(
                handler, "/api/beads/lanes/extra",
                ["api", "beads", "lanes", "extra"], {}, srv=None,
            ),
            False,
        )
        self.assertIs(
            _lanes.handle_get_lanes(handler, "/api/views", ["api", "views"], {}, srv=None),
            False,
        )


# ---------------------------------------------------------------------------
# 2. HTTP contract on the hermetic server
# ---------------------------------------------------------------------------


class _LanesHermeticMixin(_InitiativesBarHermeticMixin):
    """Re-seeds the fake bd data + projects/alphas fixtures with Lane data."""

    def setUp(self):
        super().setUp()
        # Lane fixture beads through the real fake-bd CLI end to end.
        self._write_json(self.fake_bd_data_path, LANE_BEADS)
        # Register proj_lanes (domain_alphas roster + lead mirror) beside proj_smoke.
        projects = json.loads(pathlib.Path(self.projects_path).read_text(encoding="utf-8"))
        projects["projects"].append(_lane_project_fixture(self.repo_dir))
        self._write_json(self.projects_path, projects)
        # Council personas so display-name assignee matching resolves.
        self._write_json(self.alphas_path, {"alphas": [
            {"handle": "sara", "name": "Sara", "gender": "she/her", "traits": [],
             "model": "claude-opus"},
            {"handle": "nova", "name": "Nova", "gender": "they/them", "traits": [],
             "model": "claude-sonnet"},
            {"handle": "atlas", "name": "Atlas", "gender": "he/him", "traits": [],
             "model": "claude-sonnet"},
        ]})
        _beads_store.clear_beads_read_cache()
        self._clear_all_caches()

    def tearDown(self):
        _beads_store.clear_beads_read_cache()
        super().tearDown()

    def _human_headers(self):
        return {_server.HUMAN_SESSION_HEADER: _server.get_human_session_token()}

    def _get_json(self, path, headers=None, timeout=30):
        req = urllib.request.Request(
            self.base_url + path, method="GET", headers=dict(headers or {})
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"raw": raw}


class TestLanesHTTPContract(_LanesHermeticMixin, unittest.TestCase):
    """GET /api/beads/lanes: payload shape, zero-drop map, and project fencing."""

    LANES_PATH = "/api/beads/lanes?project_id=proj_lanes"

    def test_lanes_endpoint_200_contract(self):
        status, body = self._get_json(self.LANES_PATH, headers=self._human_headers())
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"))
        self.assertEqual(body.get("project_id"), "proj_lanes")
        self.assertEqual(body.get("unassigned_lane_id"), "unassigned")
        self.assertEqual(
            body.get("counts"), {"lanes": len(HTTP_LANE_ORDER), "mapped_beads": len(LANE_BEADS)}
        )
        lanes = body.get("lanes") or []
        self.assertEqual([lane["id"] for lane in lanes], HTTP_LANE_ORDER)
        for lane in lanes:
            self.assertEqual(set(lane.keys()), LANE_SCHEMA_KEYS, lane["id"])
        # The lead mirror is covered by the default seat after wp-bl9.3
        # normalization, so no separate sara lane exists - and nothing was
        # dropped: the bead map still covers all seven rows.
        self.assertNotIn("alpha:sara", [lane["id"] for lane in lanes])
        # Zero drop: every bead id appears in the map, with the derived lane.
        self.assertEqual(body.get("bead_lanes"), EXPECTED_BEAD_LANES)
        by_id = {lane["id"]: lane for lane in lanes}
        nova = by_id["alpha:nova"]
        self.assertEqual(nova["alpha_name"], "Nova")
        self.assertEqual(nova["total_beads"], 2)
        self.assertEqual(nova["in_progress_beads"], 1)
        self.assertEqual(nova["closed_beads"], 1)
        self.assertEqual(nova["pct_complete"], 50)
        self.assertEqual(nova["initiative_ids"], ["wp-ui-epic"])
        atlas = by_id["alpha:atlas"]
        self.assertEqual(atlas["alpha_name"], "Atlas")
        self.assertEqual(atlas["open_beads"], 1)
        self.assertEqual(atlas["blocked_beads"], 1)
        unassigned = by_id["unassigned"]
        self.assertEqual(unassigned["total_beads"], 2)
        self.assertEqual(unassigned["initiative_ids"], ["initiative:ghost-run"])

    def test_missing_project_id_is_400(self):
        status, body = self._get_json("/api/beads/lanes", headers=self._human_headers())
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "missing_project_id")

    def test_unknown_project_is_404(self):
        status, body = self._get_json(
            "/api/beads/lanes?project_id=proj_missing_lanes",
            headers=self._human_headers(),
        )
        self.assertEqual(status, 404, body)
        self.assertEqual(body.get("code"), "project_not_found")

    def test_unauthenticated_request_is_401(self):
        status, body = self._get_json(self.LANES_PATH)
        self.assertEqual(status, 401, body)
        self.assertEqual(body.get("code"), "human_auth_required")

    def test_cross_project_agent_is_fenced_403(self):
        agent = {
            "kind": "agent",
            "authenticated": True,
            "thread_id": "t-lanes-fence",
            "tier": "pup",
            "project_id": "proj_smoke",
            "alpha_handle": "",
            "scope": "project",
        }
        self._patch(
            _server.WolfeDenHandler,
            "_require_valid_caller",
            lambda self_h, **kwargs: dict(agent),
        )
        status, body = self._get_json(self.LANES_PATH)
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

        # An agent with no project fence at all is denied too.
        agent_no_pid = dict(agent)
        agent_no_pid["project_id"] = ""
        self._patch(
            _server.WolfeDenHandler,
            "_require_valid_caller",
            lambda self_h, **kwargs: dict(agent_no_pid),
        )
        status, body = self._get_json(self.LANES_PATH)
        self.assertEqual(status, 403, body)
        self.assertEqual(body.get("code"), "cross_project_denied")

    def test_beads_list_route_still_served(self):
        # Route-ordering guard: /api/beads (len(parts)==2) must not be
        # swallowed by the lanes interception (len(parts)==3) above it.
        status, body = self._get_json(
            "/api/beads?project_id=proj_lanes", headers=self._human_headers()
        )
        self.assertEqual(status, 200, body)
        self.assertIsInstance(body, dict)
        dump = json.dumps(body)
        self.assertIn("wp-ui-epic", dump)
        self.assertIn("wp-solo-1", dump)


# ---------------------------------------------------------------------------
# 3. Static hygiene, live serving, index.html hooks, zero DOM loss, guide sync
# ---------------------------------------------------------------------------


class TestLanesStaticFilesAndHooks(unittest.TestCase):
    """File-level contract: encoding, line endings, syntax, hooks, docs."""

    def test_utf8_no_bom_lf(self):
        for path in (LANES_PY, LANES_JS, LANES_CSS):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name}: UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name}: must use LF line endings")
            raw.decode("utf-8")  # raises when not valid UTF-8

    @unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
    def test_node_check_lanes_module(self):
        proc = subprocess.run(
            ["node", "--check", str(LANES_JS)],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed:\n{proc.stderr}")

    def test_index_html_thin_hooks_present(self):
        text = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/beads-lanes.css">', text)
        self.assertIn('<script src="/js/beads-lanes.js"></script>', text)
        self.assertIn('id="beadsLanesBar"', text)
        self.assertIn('class="beads-lanes-bar"', text)
        self.assertIn("window.WolfeDenBeadsLanes.applyLaneFilter(items, resolveBeadsProjectId())", text)
        self.assertIn("renderInitiativeBar(laneItems)", text)
        self.assertIn("filterCockpitBeads(laneItems, byId)", text)
        self.assertIn('document.addEventListener("wolfeden:lanes-filter-changed"', text)

    def test_zero_dom_loss_of_existing_tasks_controls(self):
        text = INDEX_HTML.read_text(encoding="utf-8")
        # Initiatives bar + epic filter pills + Active|Completed toggle wiring.
        self.assertIn('id="beadsInitiativeBar"', text)
        self.assertIn("data-epic-filter", text)
        self.assertIn('document.addEventListener("wolfeden:initiatives-view-mode-changed"', text)
        self.assertIn('id="beadsInitCollapseBtn"', text)
        # Saved Views, Timeline and the initiatives bar module keep their tags.
        self.assertIn('<script src="/js/beads-saved-views.js"></script>', text)
        self.assertIn('<script src="/js/beads-timeline.js"></script>', text)
        self.assertIn('<script src="/js/beads-initiatives-bar.js"></script>', text)

    def test_living_guide_term_sync(self):
        glossary = GLOSSARY_MD.read_text(encoding="utf-8")
        headings = re.findall(r"^### (.+)$", glossary, flags=re.M)
        self.assertTrue(any(h.startswith("Lane (") for h in headings), headings)
        js = GUIDE_APP_JS.read_text(encoding="utf-8")
        block = js[js.index("var FALLBACK_GLOSSARY = ["):js.index("var FALLBACK_FAQ = [")]
        fallback_count = block.count('slug: "')
        # Dynamic parity: the fallback snapshot mirrors every live heading and
        # the embedded comment states the exact count.
        self.assertEqual(fallback_count, len(headings))
        self.assertIn(f"all {fallback_count} canonical terms", js)
        self.assertIn('slug: "lane"', block)
        faq = FAQ_MD.read_text(encoding="utf-8")
        self.assertIn("Lane** bar above the Initiatives strip", faq)


class TestLanesStaticServing(_LanesHermeticMixin, unittest.TestCase):
    """The hermetic server actually serves the new module files."""

    def test_serves_lanes_js(self):
        req = urllib.request.Request(f"{self.base_url}/js/beads-lanes.js", method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            self.assertEqual(resp.status, 200)
            body = resp.read().decode("utf-8")
        self.assertIn("WolfeDenBeadsLanes", body)

    def test_serves_lanes_css(self):
        req = urllib.request.Request(f"{self.base_url}/css/beads-lanes.css", method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            self.assertEqual(resp.status, 200)
            body = resp.read().decode("utf-8")
        self.assertIn(".beads-lanes-bar", body)


# ---------------------------------------------------------------------------
# 4. Pure Node.js unit tests for js/beads-lanes.js helpers
# ---------------------------------------------------------------------------


@unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
class TestLanesJSUnitHelpers(unittest.TestCase):
    """Node harness over the UMD exports (same idiom as the initiatives bar)."""

    def _run_node(self, body: str) -> None:
        script = (
            'const assert = require("assert");\n'
            "const bar = require(" + json.dumps(str(LANES_JS)) + ");\n"
            + body
        )
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, f"lanes Node unit tests failed:\n{proc.stderr}\n{proc.stdout}")

    def test_module_shape_and_constants(self):
        self._run_node(
            """
const keys = Object.keys(bar).sort();
assert.deepStrictEqual(keys, [
  "ALL_LANES",
  "LS_KEY",
  "UNASSIGNED_LANE_ID",
  "applyLaneFilter",
  "buildLanePillModel",
  "escapeHtml",
  "filterItemsByLane",
  "getSnapshot",
  "init",
  "normalizeLaneSelection",
  "readStoredLaneSelection",
  "renderLanesBarHtml",
  "safeAvatarUrl",
  "selectLane",
  "writeStoredLaneSelection",
]);
assert.strictEqual(bar.LS_KEY, "wolfeden.beadsLaneFilter");
assert.strictEqual(bar.ALL_LANES, "all");
assert.strictEqual(bar.UNASSIGNED_LANE_ID, "unassigned");
// UMD: the browser global and module.exports are the same object.
assert.strictEqual(globalThis.WolfeDenBeadsLanes, bar);
"""
        )

    def test_escape_html_neutralizes_xss_payloads(self):
        self._run_node(
            """
assert.strictEqual(
  bar.escapeHtml('<a href="x">&\\'</a>'),
  "&lt;a href=&quot;x&quot;&gt;&amp;&#39;&lt;/a&gt;"
);
assert.strictEqual(bar.escapeHtml(null), "");
assert.strictEqual(bar.escapeHtml(undefined), "");
assert.strictEqual(bar.escapeHtml(0), "0");
const nasty = '<img src=x onerror=alert(1)>';
const esc = bar.escapeHtml(nasty);
assert(!esc.includes("<"), "raw < must be escaped: " + esc);
assert(!esc.includes(">"), "raw > must be escaped: " + esc);
assert(esc.includes("&lt;img"), esc);
"""
        )

    def test_safe_avatar_url_allowlist(self):
        self._run_node(
            """
assert.strictEqual(bar.safeAvatarUrl("/api/alphas/nova/avatar"), "/api/alphas/nova/avatar");
assert.strictEqual(bar.safeAvatarUrl("/api/alphas/ok_handle-1/avatar"), "/api/alphas/ok_handle-1/avatar");
assert.strictEqual(bar.safeAvatarUrl("javascript:alert(1)"), "");
assert.strictEqual(bar.safeAvatarUrl("http://evil.example/x.png"), "");
assert.strictEqual(bar.safeAvatarUrl("/api/alphas/../etc/passwd"), "");
assert.strictEqual(bar.safeAvatarUrl("/api/alphas/nova/avatar?x=1"), "");
assert.strictEqual(bar.safeAvatarUrl(null), "");
assert.strictEqual(bar.safeAvatarUrl(""), "");
"""
        )

    def test_normalize_lane_selection_stale_falls_back_to_all(self):
        self._run_node(
            """
assert.strictEqual(bar.normalizeLaneSelection("", ["unassigned"]), "all");
assert.strictEqual(bar.normalizeLaneSelection(null, null), "all");
assert.strictEqual(bar.normalizeLaneSelection("all", []), "all");
assert.strictEqual(bar.normalizeLaneSelection("alpha:nova", ["alpha:nova", "unassigned"]), "alpha:nova");
assert.strictEqual(bar.normalizeLaneSelection("unassigned", ["alpha:nova"]), "all");
assert.strictEqual(bar.normalizeLaneSelection(" alpha:nova ", ["alpha:nova"]), "alpha:nova");
"""
        )

    def test_storage_roundtrip_with_fake_and_throwing_stores(self):
        self._run_node(
            """
const mkStore = (raw) => {
  let v = raw;
  return {
    getItem: (k) => (k === bar.LS_KEY ? v : null),
    setItem: (k, x) => { v = x; },
  };
};
assert.strictEqual(bar.readStoredLaneSelection(["alpha:nova"], mkStore("alpha:nova")), "alpha:nova");
assert.strictEqual(bar.readStoredLaneSelection(["alpha:other"], mkStore("alpha:nova")), "all");
assert.strictEqual(bar.readStoredLaneSelection(null, mkStore("alpha:nova")), "alpha:nova");
assert.strictEqual(bar.readStoredLaneSelection(null, mkStore(null)), "all");
assert.strictEqual(bar.readStoredLaneSelection(null, mkStore("  ")), "all");
const s = mkStore("all");
assert.strictEqual(bar.writeStoredLaneSelection("unassigned", s), true);
assert.strictEqual(s.getItem(bar.LS_KEY), "unassigned");
assert.strictEqual(bar.writeStoredLaneSelection(null, s), true);
assert.strictEqual(s.getItem(bar.LS_KEY), "all");
const thrower = {
  getItem: () => { throw new Error("nope"); },
  setItem: () => { throw new Error("nope"); },
};
assert.strictEqual(bar.readStoredLaneSelection(null, thrower), "all");
assert.strictEqual(bar.writeStoredLaneSelection("x", thrower), false);
"""
        )

    def test_filter_items_by_lane_keeps_epic_anchors(self):
        self._run_node(
            """
const items = [
  {id: "epic-ui", issue_type: "epic", status: "open"},
  {id: "t-ui-1", issue_type: "task", parent: "epic-ui"},
  {id: "t-ui-2", issue_type: "task", epic_id: "epic-ui"},
  {id: "epic-other", issue_type: "epic"},
  {id: "t-other", issue_type: "task", parent: "epic-other"},
  {id: "t-solo", issue_type: "task"},
];
const map = {"t-ui-1": "alpha:nova", "t-ui-2": "alpha:nova", "t-other": "alpha:atlas"};
const out = bar.filterItemsByLane(items, map, "alpha:nova");
assert.deepStrictEqual(out.map((x) => x.id).sort(), ["epic-ui", "t-ui-1", "t-ui-2"]);
// "all" (and empty) pass the input through untouched - same array reference.
assert.strictEqual(bar.filterItemsByLane(items, map, "all"), items);
assert.strictEqual(bar.filterItemsByLane(items, map, ""), items);
// A lane nobody maps to yields an empty selection (never a crash).
assert.deepStrictEqual(bar.filterItemsByLane(items, map, "alpha:ghost"), []);
assert.deepStrictEqual(bar.filterItemsByLane(items, null, "alpha:nova"), []);
assert.deepStrictEqual(bar.filterItemsByLane(null, map, "alpha:nova"), []);
// Zero drop inside the lane: every kept row is mapped or an anchor epic.
const kept = bar.filterItemsByLane(items, map, "alpha:atlas");
assert.deepStrictEqual(kept.map((x) => x.id).sort(), ["epic-other", "t-other"]);
"""
        )

    def test_build_lane_pill_model_totals_and_flags(self):
        self._run_node(
            """
const model = bar.buildLanePillModel([
  {id: "alpha:nova", name: "ui", alpha_handle: "nova", total_beads: 4, closed_beads: 1, pct_complete: 25},
  {id: "unassigned", name: "Unassigned / Cross-Lane", total_beads: 2, closed_beads: 0, pct_complete: 0},
]);
assert.strictEqual(model.all.id, "all");
assert.strictEqual(model.all.name, "All Lanes");
assert.strictEqual(model.all.count, 6);
assert.strictEqual(model.all.pct, 17); // round(1*100/6)
assert.strictEqual(model.lanes.length, 2);
assert.strictEqual(model.lanes[0].isUnassigned, false);
assert.strictEqual(model.lanes[1].isUnassigned, true);
assert.strictEqual(model.lanes[0].count, 4);
assert.strictEqual(model.lanes[0].pct, 25);
// Garbage rows never crash the model.
assert.deepStrictEqual(bar.buildLanePillModel(null), {
  all: {id: "all", name: "All Lanes", count: 0, pct: 0},
  lanes: [],
});
assert.deepStrictEqual(bar.buildLanePillModel([null, {name: "no id"}]).lanes, []);
"""
        )

    def test_rendered_bar_escapes_dynamic_text_and_marks_active(self):
        self._run_node(
            """
const lanes = [{
  id: 'alpha:evil',
  name: '<img src=x onerror=alert(1)>',
  alpha_handle: '"><script>alert(2)</script>',
  alpha_avatar: "javascript:alert(3)",
  total_beads: 3,
  closed_beads: 1,
  pct_complete: 33,
}];
const model = bar.buildLanePillModel(lanes);
const html = bar.renderLanesBarHtml(model, "alpha:evil");
assert(!html.includes("<img"), "raw img tag leaked: " + html);
assert(!html.includes("<script"), "raw script tag leaked: " + html);
assert(!html.includes('onerror=alert(1)"'), "attribute breakout leaked: " + html);
assert(html.includes("&lt;img"), "name must appear escaped");
// Unsafe avatar URLs render no <img> at all.
assert(!html.includes("beads-lane-avatar"), html);
// Active marking + aria-pressed on the selected pill only.
assert(html.includes('data-lane-id="alpha:evil" aria-pressed="true"'));
assert(html.includes('data-lane-id="all" aria-pressed="false"'));
// A safe avatar renders its src.
const safe = bar.buildLanePillModel([{id: "alpha:nova", name: "ui", alpha_handle: "nova",
  alpha_avatar: "/api/alphas/nova/avatar", total_beads: 1, closed_beads: 0, pct_complete: 0}]);
const safeHtml = bar.renderLanesBarHtml(safe, "all");
assert(safeHtml.includes('src="/api/alphas/nova/avatar"'), safeHtml);
assert(safeHtml.includes('data-lane-id="all" aria-pressed="true"'));
// Stale selection falls back to All Lanes being the active pill.
const stale = bar.renderLanesBarHtml(safe, "alpha:gone");
assert(stale.includes('data-lane-id="all" aria-pressed="true"'), stale);
"""
        )


# ---------------------------------------------------------------------------
# 5. CSS theme invariants
# ---------------------------------------------------------------------------


class TestLanesCSSInvariants(unittest.TestCase):
    """Dark/light parity by construction: token-only colors, responsive rules."""

    def setUp(self):
        self.css = LANES_CSS.read_text(encoding="utf-8")

    def test_no_raw_color_literals(self):
        self.assertNotIn("rgba(", self.css)
        self.assertNotIn("hsl(", self.css)
        self.assertIsNone(
            re.search(r"#[0-9a-fA-F]{3,8}\b", self.css),
            "raw hex color literal in beads-lanes.css",
        )

    def test_token_usage_and_tints(self):
        self.assertIn("var(--", self.css)
        self.assertIn("color-mix(in srgb, var(", self.css)
        for token in ("--surface", "--border", "--text", "--muted", "--claude", "--ok"):
            self.assertIn(f"var({token})", self.css, token)

    def test_touch_targets_and_responsive_rows(self):
        self.assertIn("min-height: 40px", self.css)
        self.assertIn("@media (max-width: 820px)", self.css)
        self.assertIn("@media (max-width: 480px)", self.css)
        self.assertIn("@media (pointer: coarse)", self.css)
        self.assertIn("prefers-reduced-motion", self.css)
        self.assertIn(":empty", self.css)  # the pre-JS mount div stays hidden

    def test_every_js_generated_class_is_styled(self):
        js_src = LANES_JS.read_text(encoding="utf-8")
        index_src = INDEX_HTML.read_text(encoding="utf-8")
        for name in (
            "beads-lanes-bar",
            "beads-lanes-label",
            "beads-lanes-pills",
            "beads-lane-pill",
            "beads-lane-avatar",
            "beads-lane-pill-name",
            "beads-lane-pill-handle",
            "beads-lane-pill-count",
            "beads-lane-pill-progress",
            "beads-lane-pill-progress-fill",
            "is-active",
            "is-unassigned",
        ):
            # The bar container is the static #beadsLanesBar div in index.html;
            # the JS module only fills its innerHTML. Everything else is
            # rendered by the module.
            rendered = name in js_src or (name == "beads-lanes-bar" and name in index_src)
            self.assertTrue(rendered, f"{name} never rendered by the module")
            self.assertIn(f".{name}", self.css, f"{name} never styled")


# ---------------------------------------------------------------------------
# 6. Monolith Freeze + wp-06a.17 hard gates
# ---------------------------------------------------------------------------


class TestLanesMonolithBudget(unittest.TestCase):
    """Strict freeze PASS + the brief's tighter per-file net budgets."""

    def test_strict_monolith_freeze_passes(self):
        proc = subprocess.run(
            [_python_executable(), str(FREEZE_SCRIPT), "--strict"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=300,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"strict Monolith Freeze failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_wp_06a_17_hard_gate_net_budgets(self):
        proc = subprocess.run(
            [
                "git", "diff", "--numstat", "HEAD", "--",
                "packages/wolfeden/index.html",
                "packages/wolfeden/server.py",
            ],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        net: dict[str, int] = {}
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) < 3 or parts[0] == "-" or parts[1] == "-":
                continue
            path = parts[2].strip()
            net[path] = net.get(path, 0) + int(parts[0]) - int(parts[1])
        self.assertLessEqual(
            net.get("packages/wolfeden/index.html", 0),
            INDEX_HTML_NET_BUDGET,
            f"index.html net {net.get('packages/wolfeden/index.html', 0)} exceeds "
            f"+{INDEX_HTML_NET_BUDGET}",
        )
        self.assertLessEqual(
            net.get("packages/wolfeden/server.py", 0),
            SERVER_PY_NET_BUDGET,
            f"server.py net {net.get('packages/wolfeden/server.py', 0)} exceeds "
            f"+{SERVER_PY_NET_BUDGET}",
        )


if __name__ == "__main__":
    unittest.main()