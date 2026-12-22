"""Hermetic verification suite for wp-e3l.10: Dedicated Performance Page,
Command Nav Reorder & Live Agent Activity Tree.

Covers:
1. Static hygiene (UTF-8 no BOM, LF line endings), DOM ownership split between
   ``#performanceView`` and ``#usageView``, and exact Command Nav order
   (Tasks -> Projects -> Usage -> Performance -> Schedule -> Memory, wp-06a.22).
2. Pure Node.js unit tests for ``packages/wolfeden/js/performance-activity-tree.js``:
   status classification, hierarchical lineage (Den Lead / Project -> Lead Alpha ->
   Betas -> Pups/Reviewers), cycle safety, archived exclusion, quiet hero
   ("All quiet — 0 agents running"), filtering with ancestor context, XSS escaping,
   and browser-local TZ formatting.
3. Hermetic Chromium Playwright E2E tests across Dark & Light themes and Desktop/Mobile:
   - Command Nav order, ``#performance`` / ``#command/performance`` hash routes,
     and Command Palette switching
   - Live Agent Activity Tree with multi-tier hierarchy, status filter pills,
     click-to-jump directly into a thread, and unmistakable calm quiet state
   - Split verification (#usageFleetPanel + #usageFleetEngineBar, #usageScalingCard,
     #packAnalyticsCard, #kpiActive on #performanceView; Spend/Quotas/Savings/Daily
     Trend/Model Spend on #usageView)
   - WCAG AA (>= 4.5:1) contrast checks in Dark and Light modes and zero errors.
"""

from __future__ import annotations

import datetime as _dt
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox

install_test_sandbox()

from tests.test_four_page_nav_shell import CONTRAST_CHECK_JS  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_EVALUATE,
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
SHELL_JS = WOLFEDEN_DIR / "js" / "four-page-shell.js"
PAT_JS = WOLFEDEN_DIR / "js" / "performance-activity-tree.js"
GUIDE_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
GLOSSARY_MD = ROOT / "docs" / "glossary.md"
FAQ_MD = ROOT / "docs" / "faq.md"
NODE_AVAILABLE = shutil.which("node") is not None


class TestPerformancePageStaticAndDOMContract(unittest.TestCase):
    """Static hygiene, Command Nav order, and #performanceView vs #usageView DOM ownership."""

    def test_files_utf8_no_bom_and_lf(self):
        for path in (INDEX_HTML, GUIDE_HTML, SHELL_JS, PAT_JS, GUIDE_JS, GLOSSARY_MD, FAQ_MD):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

    def test_command_nav_order_and_view_split_in_index_html(self):
        html = INDEX_HTML.read_text(encoding="utf-8")

        # 1) Exact Command sidebar order (wp-06a.22): Tasks -> Projects -> Usage -> Agent Ops (Performance, Schedule, Memory)
        nav_match = re.search(r'<nav[^>]*id="commandSidebar"[^>]*>(.*?)</nav>', html, re.S)
        self.assertIsNotNone(nav_match, "Missing #commandSidebar")
        nav_views = re.findall(r'data-command-view="([^"]+)"', nav_match.group(1))
        self.assertEqual(
            nav_views,
            # wp-06a.22: core views first, then the Agent Ops collapsible group.
            ["tasks", "projects", "usage", "performance", "schedules", "memory"],
        )

        # 2) Extract #performanceView and #usageView sections and assert clean panel ownership
        perf_m = re.search(r'<section[^>]*id="performanceView"[^>]*>(.*?)</section>', html, re.S)
        usage_m = re.search(r'<section[^>]*id="usageView"[^>]*>(.*?)</section>', html, re.S)
        self.assertIsNotNone(perf_m, "Missing #performanceView section")
        self.assertIsNotNone(usage_m, "Missing #usageView section")
        perf_html = perf_m.group(1)
        usage_html = usage_m.group(1)

        for perf_id in (
            'data-command-breadcrumb="performance"',
            'id="perfActivityTreeCard"',
            'id="kpiActive"',
            'id="usageFleetPanel"',
            'id="usageFleetEngineBar"',
            'id="usageScalingCard"',
            'id="packAnalyticsCard"',
        ):
            self.assertIn(perf_id, perf_html, f"Expected {perf_id} inside #performanceView")
            self.assertNotIn(perf_id, usage_html, f"{perf_id} must not remain duplicated inside #usageView")

        # Live Agent Activity Tree must sit at the top of #performanceView (above Fleet & Scaling)
        self.assertLess(perf_html.index('id="perfActivityTreeCard"'), perf_html.index('id="usageFleetPanel"'))
        self.assertLess(perf_html.index('id="usageFleetPanel"'), perf_html.index('id="usageScalingCard"'))
        self.assertLess(perf_html.index('id="usageScalingCard"'), perf_html.index('id="packAnalyticsCard"'))

        for usage_id in (
            'data-command-breadcrumb="usage"',
            'id="overageHeroCard"',
            'id="providerQuotaCard"',
            'id="kpiTotalCost"',
            'id="kpiWeekly"',
            'id="kpiCache"',
            'id="savingsCard"',
            'id="dailyTrendCard"',
            'id="dailyTrendExpandBtn"',
            'id="splitPackrun"',
            'id="usageTableBody"',
        ):
            self.assertIn(usage_id, usage_html, f"Expected {usage_id} inside #usageView")

        self.assertIn('<script src="/js/performance-activity-tree.js"></script>', html)
        # Must-Fix review regressions: race-safe window refresh, polling/visibility/model-mode hooks, vLLM GPU status
        self.assertIn('const perfUsageLoader = uxCreateMonotonicLoader("perfUsage")', html)
        self.assertIn('if (state.view === "performance") fetchPerformance({ skipSessions: true })', html)
        self.assertIn('else if (state.view === "performance") fetchPerformance({ skipSessions: true })', html)
        self.assertIn('const engineOffline = isPerf ? (w.vllm_online === false) : (w.basalt_online === false)', html)
        self.assertIn('w.vllm_slot_cap', html)


@unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
class TestActivityTreeNodeUnit(unittest.TestCase):
    """Pure Node.js unit tests for packages/wolfeden/js/performance-activity-tree.js."""

    def test_node_syntax_and_unit_behavior(self):
        for mod in (PAT_JS, SHELL_JS, GUIDE_JS):
            proc_chk = subprocess.run(["node", "--check", str(mod)], capture_output=True, text=True, timeout=20)
            self.assertEqual(proc_chk.returncode, 0, f"node --check failed on {mod.name}:\n{proc_chk.stderr}")

        script = f"""
const assert = require("assert");
const pat = require({json.dumps(str(PAT_JS))});
const shell = require({json.dumps(str(SHELL_JS))});

assert.deepStrictEqual(
  Array.from(shell.COMMAND_VIEW_IDS),
  ["tasks", "performance", "usage", "schedules", "memory", "projects"]
);
assert.strictEqual(shell.normalizeViewName("performance", "tasks"), "performance");
assert.strictEqual(shell.normalizeViewName("perf", "tasks"), "performance");
assert.strictEqual(shell.resolvePageForView("performance"), "command");
assert.deepStrictEqual(shell.parseShellHashRoute("#performance"), {{
  view: "performance", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#command/performance"), {{
  view: "performance", page: "command", beadId: "", outputId: ""
}});

const NOW = Date.parse("2026-12-21T17:15:00Z");
const RECENT = "2026-12-21T17:10:00Z";
const OLD = "2026-12-21T12:00:00Z";

// Status classification priority: blocked > running > active > idle
assert.strictEqual(pat.classifyActivityStatus({{ status: "blocked" }}, {{ nowMs: NOW }}), "blocked");
assert.strictEqual(pat.classifyActivityStatus({{ status: "running", has_pending_approval: true }}, {{ nowMs: NOW }}), "blocked");
assert.strictEqual(pat.classifyActivityStatus({{ status: "running", blocker_summary: "Need approval" }}, {{ nowMs: NOW }}), "blocked");
assert.strictEqual(pat.classifyActivityStatus({{ status: "done", blocker_summary: "old note", updated_at: OLD }}, {{ nowMs: NOW }}), "idle");
assert.strictEqual(pat.classifyActivityStatus({{ status: "running", updated_at: OLD }}, {{ nowMs: NOW }}), "running");
assert.strictEqual(pat.classifyActivityStatus({{ is_running: true, updated_at: OLD }}, {{ nowMs: NOW }}), "running");
assert.strictEqual(pat.classifyActivityStatus({{ status: "done", updated_at: RECENT }}, {{ nowMs: NOW }}), "active");
assert.strictEqual(pat.classifyActivityStatus({{ status: "done", updated_at: OLD }}, {{ nowMs: NOW }}), "idle");

// Quiet state hero & filter pills
const quietSessions = [
  {{ id: "a1", project_id: "p1", role: "alpha", display_title: "Wolfe", status: "done", updated_at: OLD }},
  {{ id: "b1", project_id: "p1", parent_id: "a1", role: "beta", display_title: "Rowan", status: "done", updated_at: RECENT }},
];
const quietProjects = [{{ id: "p1", name: "WolfePack", slug: "wolfepack", color: "#e89c52" }}];
const quietTree = pat.buildActivityTree(quietSessions, quietProjects, null, {{ nowMs: NOW }});
assert.deepStrictEqual(quietTree.counts, {{ all: 2, running: 0, active: 1, idle: 1, blocked: 0 }});
const quietHtml = pat.renderActivityTreeHtml(quietTree, {{ filter: "all" }});
assert(quietHtml.includes("All quiet — 0 agents running"), "Quiet hero missing: " + quietHtml);
assert(quietHtml.includes('data-activity-state="quiet"'));
for (const key of ["all", "running", "active", "idle", "blocked"]) {{
  assert(quietHtml.includes('data-activity-filter="' + key + '"'), "Missing filter pill: " + key);
}}

// Multi-tier hierarchy: Den Lead + Project -> Lead Alpha -> Betas -> Pups/Reviewers + cycle safety + archived exclusion
// Also verifies denLead.thread_id alias matching and Den Lead children carrying project_id stay in Den Lead lineage.
const sessions = [
  {{ id: "den-seat", session_id: "den-seat-alias", is_den_lead: true, scope: "den", role: "den_lead", display_title: "Den Lead", status: "done", updated_at: RECENT }},
  {{ id: "den-auditor", scope: "den", project_id: "p1", parent_id: "den-seat-alias", role: "reviewer", display_title: "Security Audit", status: "running", updated_at: RECENT }},
  {{ id: "alpha-1", project_id: "p1", role: "alpha", display_title: "Wolfe Alpha", status: "active", updated_at: RECENT }},
  {{ id: "beta-1", project_id: "p1", role: "beta", display_title: "Rowan Beta", status: "running", updated_at: RECENT }},
  {{ id: "pup-1", project_id: "p1", parent_id: "beta-1", role: "pup", display_title: "Build <XSS>", status: "blocked", blocker_summary: "<img onerror=alert(1)>", updated_at: RECENT }},
  {{ id: "rev-1", project_id: "p1", parent_id: "beta-1", role: "reviewer", display_title: "GLM Reviewer", status: "done", updated_at: OLD }},
  {{ id: "archived-1", project_id: "p1", role: "pup", display_title: "Archived Shift", status: "running", archived: true, updated_at: RECENT }},
  {{ id: "cyc-a", project_id: "p2", parent_id: "cyc-b", role: "beta", display_title: "Cycle A", status: "done", updated_at: OLD }},
  {{ id: "cyc-b", project_id: "p2", parent_id: "cyc-a", role: "pup", display_title: "Cycle B", status: "done", updated_at: OLD }},
];
const projects = [
  {{ id: "p1", name: "WolfePack", slug: "wolfepack", color: "#e89c52" }},
  {{ id: "p2", name: "CycleTest", slug: "cycletest", color: "javascript:alert(1)" }},
];
const tree = pat.buildActivityTree(sessions, projects, {{ thread_id: "den-seat-alias", name: "Den Lead" }}, {{ nowMs: NOW }});
assert.strictEqual(tree.counts.all, 8);
assert.strictEqual(tree.counts.running, 2);
assert.strictEqual(tree.counts.blocked, 1);
assert.strictEqual(tree.roots[0].groupType, "den_lead");
assert.strictEqual(tree.roots[0].children[0].id, "den-seat");
assert.strictEqual(tree.roots[0].children[0].children[0].id, "den-auditor");

const wpGroup = tree.roots.find(r => r.projectId === "p1");
assert(wpGroup, "WolfePack project group missing");
assert.strictEqual(wpGroup.children.length, 1);
assert.strictEqual(wpGroup.children[0].id, "alpha-1");
assert.strictEqual(wpGroup.children[0].children[0].id, "beta-1");
assert.strictEqual(wpGroup.children[0].children[0].children.length, 2);

// Filter by blocked preserves Alpha -> Beta ancestor context and marks contextOnly
const blk = pat.filterActivityTree(tree, "blocked");
assert.strictEqual(blk.matchedAgents, 1);
assert.strictEqual(blk.roots.length, 1);
const blkAlpha = blk.roots[0].children[0];
assert.strictEqual(blkAlpha.id, "alpha-1");
assert.strictEqual(blkAlpha.contextOnly, true);
assert.strictEqual(blkAlpha.children[0].contextOnly, true);
assert.strictEqual(blkAlpha.children[0].children[0].id, "pup-1");
assert(!blkAlpha.children[0].children[0].contextOnly, "matched node must not be contextOnly");

// XSS escaping & safe inline color
const rendered = pat.renderActivityTreeHtml(tree, {{ filter: "all" }});
assert(!rendered.includes("<img onerror"), "Unescaped blocker summary!");
assert(!rendered.includes("Build <XSS>"), "Unescaped title!");
assert(!rendered.includes("javascript:alert"), "Unsafe inline project color!");
assert(rendered.includes('<ul class="pat-branch" role="group">'), "Nested tree branch should use role=group");
assert(rendered.includes('role="treeitem" aria-expanded="true"'), "Parent treeitem should expose aria-expanded");

// Local timestamp formatting (non-empty for valid ISO, empty for invalid)
const ts = pat.formatLocalTimestamp(RECENT);
assert(ts && ts.length > 4, "Expected formatted local timestamp, got: " + ts);
assert.strictEqual(pat.formatLocalTimestamp("not-a-date"), "");

console.log(JSON.stringify({{ ok: true }}));
"""
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(script)
            tmp_path = pathlib.Path(tf.name)
        try:
            proc = subprocess.run(["node", str(tmp_path)], capture_output=True, text=True, timeout=20)
            self.assertEqual(proc.returncode, 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertTrue(json.loads(proc.stdout.strip())["ok"])
        finally:
            tmp_path.unlink(missing_ok=True)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestPerformancePagePlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """Real Chromium Playwright E2E tests for #performanceView, Activity Tree & Nav Reorder."""

    def _now_iso(self, minutes_ago: int = 0) -> str:
        t = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=minutes_ago)
        return t.strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_performance_page_activity_tree_nav_order_and_contrast(self):
        recent = self._now_iso(2)
        old = self._now_iso(180)
        active_sessions_payload = {
            "sessions": [
                {
                    "id": "den-lead-1",
                    "label": "Den Lead",
                    "display_title": "Den Lead · Portfolio",
                    "role": "den_lead",
                    "scope": "den",
                    "is_den_lead": True,
                    "status": "done",
                    "model": "claude-opus",
                    "updated_at": recent,
                    "status_preview": "Monitoring all projects",
                },
                {
                    "id": "alpha-wp-1",
                    "label": "Wolfe Alpha",
                    "display_title": "Wolfe · Lead Alpha",
                    "role": "alpha",
                    "project_id": "proj-wp",
                    "status": "done",
                    "model": "claude-opus",
                    "updated_at": recent,
                    "status_preview": "Coordinating v1.5 polish",
                },
                {
                    "id": "beta-rowan-1",
                    "label": "Rowan Beta",
                    "display_title": "Rowan · Performance Page",
                    "role": "beta",
                    "project_id": "proj-wp",
                    "parent_id": "alpha-wp-1",
                    "status": "running",
                    "model": "gemini-neon",
                    "updated_at": recent,
                    "status_preview": "Running Playwright E2E checks",
                },
                {
                    "id": "pup-blocked-1",
                    "label": "Pup Blocked",
                    "display_title": "Pup · Approval Needed",
                    "role": "pup",
                    "project_id": "proj-wp",
                    "parent_id": "beta-rowan-1",
                    "status": "blocked",
                    "blocker_summary": "Waiting on Tier-2 approval",
                    "model": "local-basalt",
                    "updated_at": recent,
                },
                {
                    "id": "beta-idle-1",
                    "label": "Idle Beta",
                    "display_title": "Sable · Resting Beta",
                    "role": "beta",
                    "project_id": "proj-wp",
                    "parent_id": "alpha-wp-1",
                    "status": "done",
                    "model": "claude-sonnet",
                    "updated_at": old,
                },
                {
                    "id": "rev-active-1",
                    "label": "Active Reviewer",
                    "display_title": "Reviewer · Current PR",
                    "role": "reviewer",
                    "project_id": "proj-wp",
                    "parent_id": "beta-rowan-1",
                    "status": "waiting",
                    "model": "glm-pro",
                    "updated_at": recent,
                },
            ],
            "projects": [
                {"id": "proj-wp", "name": "WolfePack", "slug": "wolfepack", "color": "#e89c52", "status": "active"}
            ],
            "den_lead": {"thread_id": "den-lead-1", "name": "Den Lead"},
        }
        quiet_sessions_payload = {
            "sessions": [
                {
                    "id": "alpha-quiet-1",
                    "label": "Wolfe Alpha",
                    "display_title": "Wolfe · Resting",
                    "role": "alpha",
                    "project_id": "proj-wp",
                    "status": "done",
                    "model": "claude-opus",
                    "updated_at": old,
                }
            ],
            "projects": active_sessions_payload["projects"],
            "den_lead": None,
        }

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for theme in ("dark", "light"):
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                    if theme == "light":
                        ctx.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                    page = ctx.new_page()
                    page_errors = []
                    bad_http = []
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.on("response", lambda r: bad_http.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                    sessions_mode = {"payload": active_sessions_payload}

                    def _fulfill_sessions(route):
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"sessions": sessions_mode["payload"]["sessions"]}),
                        )

                    page.route(re.compile(r"/api/sessions(\?|$)"), _fulfill_sessions)
                    page.route(
                        re.compile(r"/api/projects(\?|$)"),
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"projects": sessions_mode["payload"]["projects"], "active_project_id": ""}),
                        ),
                    )
                    page.route(
                        re.compile(r"/api/den-lead(\?|$)"),
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"den_lead": sessions_mode["payload"]["den_lead"]}),
                        ),
                    )
                    page.route(
                        re.compile(r"/api/sessions/[^/?]+(\?|$)"),
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"meta": active_sessions_payload["sessions"][3], "items": []}),
                        ),
                    )
                    page.route(
                        re.compile(r"/api/sessions/[^/?]+/checkpoints(\?|$)"),
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"checkpoints": []}),
                        ),
                    )
                    page.route(
                        re.compile(r"/api/sessions/[^/?]+/stream(\?|$)"),
                        lambda route: route.fulfill(
                            status=200,
                            content_type="text/event-stream",
                            body="event: ping\ndata: {}\n\n",
                        ),
                    )

                    try:
                        # 1) Deep-link directly to #command/performance
                        page.goto(self.base_url + "/#command/performance", wait_until="domcontentloaded")
                        page.wait_for_selector("#performanceView.open", timeout=20000)
                        if theme == "light":
                            page.evaluate(LIGHT_THEME_EVALUATE)

                        # Command sidebar exact order
                        nav_order = page.evaluate(
                            "() => Array.from(document.querySelectorAll('#commandSidebar [data-command-view]')).map(b => b.dataset.commandView)"
                        )
                        self.assertEqual(
                            nav_order,
                            # wp-06a.22: core views first, then the Agent Ops group.
                            ["tasks", "projects", "usage", "performance", "schedules", "memory"],
                            f"[{theme}] wrong command nav order: {nav_order}",
                        )
                        self.assertEqual(
                            page.locator('#commandSidebar [data-command-view="performance"]').get_attribute("aria-current"),
                            "page",
                        )

                        # Live Agent Activity Tree populated with live hierarchy
                        page.wait_for_selector('#perfActivityTreeList [data-activity-thread-id="pup-blocked-1"]', timeout=15000)
                        hero_text = page.locator("#perfActivityHero").inner_text()
                        self.assertIn("1 agent running", hero_text)
                        self.assertIn("1 blocked", hero_text)

                        # Filter pills: Blocked shows blocked Pup + ancestor context; hides idle Beta & active Reviewer
                        page.click('#perfActivityTreeCard [data-activity-filter="blocked"]')
                        self.assertTrue(page.locator('#perfActivityTreeList [data-activity-thread-id="pup-blocked-1"]').is_visible())
                        self.assertEqual(
                            page.locator('#perfActivityTreeList [data-activity-thread-id="beta-idle-1"]').count(),
                            0,
                        )
                        self.assertEqual(
                            page.locator('#perfActivityTreeList [data-activity-thread-id="rev-active-1"]').count(),
                            0,
                        )

                        page.click('#perfActivityTreeCard [data-activity-filter="all"]')
                        self.assertTrue(page.locator('#perfActivityTreeList [data-activity-thread-id="beta-idle-1"]').is_visible())
                        self.assertTrue(page.locator('#perfActivityTreeList [data-activity-thread-id="rev-active-1"]').is_visible())

                        # Verify Performance panels are mounted inside #performanceView
                        self.assertTrue(page.locator("#performanceView #usageFleetPanel").is_visible())
                        self.assertTrue(page.locator("#performanceView #usageFleetEngineBar").is_visible())
                        self.assertTrue(page.locator("#performanceView #usageScalingCard").is_visible())
                        self.assertTrue(page.locator("#performanceView #packAnalyticsCard").is_visible())
                        self.assertTrue(page.locator("#performanceView #kpiActive").is_visible())

                        # WCAG AA contrast checks in Dark & Light on Live hero, pills, rows & breadcrumb
                        live_ratios = page.evaluate(
                            CONTRAST_CHECK_JS,
                            [
                                '#performanceView [data-command-breadcrumb="performance"] .command-breadcrumb-current',
                                "#perfActivityHero .pat-hero-headline",
                                "#perfActivityHero .pat-hero-subtext",
                                '#perfActivityTreeCard .pat-filter-pill.is-active',
                                '#perfActivityTreeList [data-activity-thread-id="beta-rowan-1"] .pat-agent-title',
                                '#perfActivityTreeList [data-activity-thread-id="beta-rowan-1"] .pat-status-pill',
                                '#perfActivityTreeList [data-activity-thread-id="pup-blocked-1"] .pat-status-pill',
                            ],
                        )
                        for sel, val in live_ratios.items():
                            self.assertGreaterEqual(val, 4.5, f"[{theme}] live contrast fail on {sel}: {val}")

                        # Click-to-jump from Activity Tree directly into the blocked Pup thread
                        page.click('#perfActivityTreeList [data-activity-thread-id="pup-blocked-1"]')
                        page.wait_for_function(
                            "() => !document.getElementById('performanceView').classList.contains('open')",
                            timeout=10000,
                        )
                        self.assertEqual(
                            page.evaluate("() => document.getElementById('appSidebar').dataset.activePage"),
                            "threads",
                        )

                        # Command Palette entry navigates to Performance (switch payload to quiet
                        # before clicking so the async /api/sessions refresh doesn't overwrite quiet state)
                        page.click("#openCmdPalette")
                        page.wait_for_selector("#cmdModal.open", timeout=5000)
                        page.fill("#cmdInput", "Performance")
                        page.wait_for_selector("#cmdList .cmd-item", timeout=5000)
                        sessions_mode["payload"] = quiet_sessions_payload
                        page.click("#cmdList .cmd-item")
                        page.wait_for_selector("#performanceView.open", timeout=10000)

                        # Quiet state ("All quiet — 0 agents running") + filter pills + AA contrast
                        page.evaluate(
                            """(payload) => {
                              const api = window.WolfeDenActivityTree;
                              const tree = api.buildActivityTree(payload.sessions, payload.projects, null);
                              document.getElementById('perfActivityTreeBody').innerHTML = api.renderActivityTreeHtml(tree, { filter: 'all' });
                            }""",
                            quiet_sessions_payload,
                        )
                        quiet_hero = page.locator("#perfActivityHero")
                        self.assertIn("All quiet — 0 agents running", quiet_hero.inner_text())
                        self.assertEqual(quiet_hero.get_attribute("data-activity-state"), "quiet")
                        self.assertTrue(page.locator('#perfActivityTreeCard [data-activity-filter="running"]').is_visible())

                        quiet_ratios = page.evaluate(
                            CONTRAST_CHECK_JS,
                            [
                                "#perfActivityHero.is-quiet .pat-hero-headline",
                                "#perfActivityHero.is-quiet .pat-hero-subtext",
                                '#perfActivityTreeCard [data-activity-filter="all"]',
                            ],
                        )
                        for sel, val in quiet_ratios.items():
                            self.assertGreaterEqual(val, 4.5, f"[{theme}] quiet hero contrast fail on {sel}: {val}")

                        # Usage view stays cleanly focused on Spend & Quotas (no duplicated performance panels)
                        page.click('#commandSidebar [data-command-view="usage"]')
                        page.wait_for_selector("#usageView.open", timeout=10000)
                        self.assertTrue(page.locator("#usageView #overageHeroCard").is_visible())
                        self.assertTrue(page.locator("#usageView #providerQuotaCard").is_visible())
                        self.assertEqual(page.locator("#usageView #usageFleetPanel").count(), 0)
                        self.assertEqual(page.locator("#usageView #usageScalingCard").count(), 0)
                        self.assertEqual(page.locator("#usageView #packAnalyticsCard").count(), 0)

                        # Mobile narrow viewport (390x844) on Performance view has zero horizontal overflow
                        page.set_viewport_size({"width": 390, "height": 844})
                        page.evaluate("() => window._switchView('performance')")
                        page.wait_for_selector("#performanceView.open", timeout=10000)
                        overflow_x = page.evaluate(
                            "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                        )
                        self.assertLessEqual(overflow_x, 1, f"[{theme}] mobile overflow on #performanceView: {overflow_x}")

                        self.assertEqual(page_errors, [], f"[{theme}] page_errors={page_errors}")
                        self.assertEqual(bad_http, [], f"[{theme}] bad_http={bad_http}")
                    finally:
                        ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
