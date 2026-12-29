"""Hermetic verification suite for wp-dop.1: 4-Page Top-Level Shell & Per-Page Sidebars.

Covers:
1. Static hygiene (UTF-8 no BOM, LF line endings) and ``node --check`` across
   ``packages/wolfeden/js/four-page-shell.js`` and inline ``<script>`` blocks in
   ``packages/wolfeden/index.html``.
2. Pure Node.js unit tests for ``WolfeDenShell`` route/page normalization, hash
   deep-link parsing (``#bead=<id>``, ``#tasks``, ``#settings``, ``#inbox``,
   ``#command/*``, ``#cron``, ``#schedules``, ``#memory``, ``#usage``, ``#projects``),
   and Standalone Beads pill formatting.
3. Hermetic Chromium Playwright E2E tests across Desktop (1440x900), iPad
   (768x1024), and Mobile (390x844) in both Dark and Light themes:
   - Single-row zero-wrap 4-page ``#navTabs`` geometry (``Threads | Inbox | Command | gear``)
   - Contextual per-page left sidebars with zero stranded Threads chrome
   - Eliminated Settings double-sidebar (``#settingsNav`` + sticky ``#settingsSearchBar``
     promoted into ``#settingsSidebarPane``, zero inner ``#settingsNav`` inside ``#settingsView``)
   - All 6 Command sub-pages (Tasks, Projects, Usage + Agent Ops: Performance,
     Schedule, Memory) + uniform
     ``Command / <Subpage>`` breadcrumbs + Standalone active-first pill count
   - Backward-compatible deep links (``#bead=<id>``, ``#tasks``, ``#settings``,
     ``#inbox``, ``#command/*``) and ``switchView(...)``
   - WCAG AA (>= 4.5:1) contrast checks in Dark and Light modes and zero errors.
"""

from __future__ import annotations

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

from tests._isolation import install_test_sandbox, launch_chromium_hermetic

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_EVALUATE,
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    SYNTHETIC_BEADS,
    _HermeticE2EServerMixin,
    sync_playwright,
)

INDEX_HTML = WOLFEDEN_DIR / "index.html"
SHELL_JS = WOLFEDEN_DIR / "js" / "four-page-shell.js"
NODE_AVAILABLE = shutil.which("node") is not None


CONTRAST_CHECK_JS = """(selectors) => {
  const parseRgba = (s) => {
    if (!s || s === 'transparent') return [0, 0, 0, 0];
    const m = s.match(/rgba?\\((\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?)(?:,\\s*(\\d+(?:\\.\\d+)?))?\\)/);
    if (!m) return null;
    return [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]];
  };
  const blend = (fg, bg) => {
    const a = fg[3];
    return [fg[0] * a + bg[0] * (1 - a), fg[1] * a + bg[1] * (1 - a), fg[2] * a + bg[2] * (1 - a), 1];
  };
  const isLight = document.documentElement.getAttribute('data-theme') === 'light';
  const baseBg = isLight ? [244, 238, 227, 1] : [22, 19, 17, 1];
  const effectiveBg = (el) => {
    const chain = [];
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const cs = getComputedStyle(cur);
      const c = parseRgba(cs.backgroundColor);
      if (c && c[3] > 0) chain.push(c);
      cur = cur.parentElement;
    }
    let bg = baseBg;
    for (let i = chain.length - 1; i >= 0; i--) bg = blend(chain[i], bg);
    return bg;
  };
  const lum = (rgb) => {
    const [r, g, b] = rgb.slice(0, 3).map(v => {
      const s = v / 255;
      return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const ratio = (c1, c2) => {
    const l1 = lum(c1), l2 = lum(c2);
    return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
  };
  const out = {};
  for (const sel of selectors) {
    const el = document.querySelector(sel);
    if (!el) continue;
    const cs = getComputedStyle(el);
    const fg = parseRgba(cs.color);
    if (!fg) continue;
    const bg = effectiveBg(el);
    const effFg = fg[3] < 1 ? blend(fg, bg) : fg;
    out[sel] = +ratio(effFg, bg).toFixed(2);
  }
  return out;
}"""


def _extract_inline_scripts(html_text: str) -> str:
    blocks = [
        m.group(1)
        for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html_text, re.S)
    ]
    return "\n;\n".join(blocks)


@unittest.skipUnless(NODE_AVAILABLE, "node not available on PATH")
class TestFourPageShellJSAndHygiene(unittest.TestCase):
    """Static hygiene, syntax validation, and pure Node.js unit tests for four-page-shell.js."""

    def test_utf8_no_bom_lf_and_node_check(self):
        for path in (INDEX_HTML, SHELL_JS):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

        proc_mod = subprocess.run(["node", "--check", str(SHELL_JS)], capture_output=True, text=True, timeout=20)
        self.assertEqual(proc_mod.returncode, 0, f"node --check failed on {SHELL_JS.name}:\n{proc_mod.stderr}")

        inline_js = _extract_inline_scripts(INDEX_HTML.read_text(encoding="utf-8"))
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(inline_js)
            tmp_path = pathlib.Path(tf.name)
        try:
            proc_idx = subprocess.run(["node", "--check", str(tmp_path)], capture_output=True, text=True, timeout=20)
            self.assertEqual(proc_idx.returncode, 0, f"node --check failed on index.html:\n{proc_idx.stderr}")
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_four_page_shell_helper_contract(self):
        script = f"""
const shell = require({json.dumps(str(SHELL_JS))});
const assert = require("assert");

assert.deepStrictEqual(Array.from(shell.TOP_PAGES), ["threads", "inbox", "command", "settings"]);
assert.deepStrictEqual(
  Array.from(shell.COMMAND_VIEW_IDS),
  ["tasks", "performance", "usage", "schedules", "memory", "projects"]
);

// normalizeViewName + resolvePageForView
assert.strictEqual(shell.normalizeViewName("command", ""), "tasks");
assert.strictEqual(shell.normalizeViewName("command", "memory"), "memory");
assert.strictEqual(shell.normalizeViewName("command", "performance"), "performance");
assert.strictEqual(shell.normalizeViewName("perf", "tasks"), "performance");
assert.strictEqual(shell.normalizeViewName("cron", "tasks"), "schedules");
assert.strictEqual(shell.normalizeViewName("beads", "usage"), "tasks");
assert.strictEqual(shell.normalizeViewName("inbox", "usage"), "inbox");
assert.strictEqual(shell.normalizeViewName("settings", "usage"), "settings");

assert.strictEqual(shell.resolvePageForView("threads"), "threads");
assert.strictEqual(shell.resolvePageForView("inbox"), "inbox");
assert.strictEqual(shell.resolvePageForView("command"), "command");
assert.strictEqual(shell.resolvePageForView("tasks"), "command");
assert.strictEqual(shell.resolvePageForView("bead-show"), "command");
assert.strictEqual(shell.resolvePageForView("performance"), "command");
assert.strictEqual(shell.resolvePageForView("perf"), "command");
assert.strictEqual(shell.resolvePageForView("schedules"), "command");
assert.strictEqual(shell.resolvePageForView("cron"), "command");
assert.strictEqual(shell.resolvePageForView("memory"), "command");
assert.strictEqual(shell.resolvePageForView("usage"), "command");
assert.strictEqual(shell.resolvePageForView("projects"), "command");
assert.strictEqual(shell.resolvePageForView("settings"), "settings");

// parseShellHashRoute backward-compat & new routes
assert.deepStrictEqual(shell.parseShellHashRoute("#bead=wp-dop.1"), {{
  view: "bead-show", page: "command", beadId: "wp-dop.1", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#tasks"), {{
  view: "tasks", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#performance"), {{
  view: "performance", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#perf"), {{
  view: "performance", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#command/performance"), {{
  view: "performance", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#usage"), {{
  view: "usage", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#schedules"), {{
  view: "schedules", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#cron"), {{
  view: "schedules", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#memory"), {{
  view: "memory", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#projects"), {{
  view: "projects", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#settings"), {{
  view: "settings", page: "settings", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#inbox"), {{
  view: "inbox", page: "inbox", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#inbox/report-42"), {{
  view: "inbox", page: "inbox", beadId: "", outputId: "report-42"
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#command"), {{
  view: "command", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#command/cron"), {{
  view: "schedules", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#command/memory"), {{
  view: "memory", page: "command", beadId: "", outputId: ""
}});
assert.deepStrictEqual(shell.parseShellHashRoute("#command/settings"), {{
  view: "settings", page: "settings", beadId: "", outputId: ""
}});
assert.strictEqual(shell.parseShellHashRoute(""), null);
assert.strictEqual(shell.parseShellHashRoute("#"), null);
assert.strictEqual(shell.parseShellHashRoute("#unknown-route"), null);

// Standalone Beads pill formatting
assert.strictEqual(shell.formatStandalonePillMeta(8, 30, "\\u00b7"), "8 active \\u00b7 30");
assert.strictEqual(shell.formatStandalonePillMeta(0, 0, "\\u00b7"), "0 active \\u00b7 0");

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
class TestFourPageNavShellPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """Real Chromium Playwright tests for wp-dop.1 across viewports and Dark/Light themes."""

    def setUp(self):
        super().setUp()
        # Include standalone open + closed beads so we also verify Standalone active-first pill formatting.
        extended_beads = list(SYNTHETIC_BEADS) + [
            {"id": "solo-open-1", "title": "Standalone Open 1", "issue_type": "task", "status": "open", "priority": 2},
            {"id": "solo-closed-1", "title": "Standalone Closed 1", "issue_type": "task", "status": "closed", "priority": 3},
        ]
        self._patch(
            _beads_store.BeadsClient,
            "list_beads",
            lambda self_cli, *a, **kw: {"ok": True, "beads": list(extended_beads)},
        )

        def _fake_get_bead(self_cli, project_cwd, bead_id, *a, **kw):
            for b in extended_beads:
                if b["id"] == bead_id:
                    return {"ok": True, "bead": dict(b)}
            return {"ok": False, "error": f"bead {bead_id} not found"}

        self._patch(_beads_store.BeadsClient, "get_bead", _fake_get_bead)
        self._clear_all_caches()

    def _assert_single_row_nav(self, page, label: str):
        """Assert #navTabs renders 4 tabs on a single horizontal row with zero wrapping or overflow."""
        geo = page.evaluate(
            """() => {
                const container = document.getElementById('navTabs');
                if (!container) return { error: 'missing #navTabs' };
                const cRect = container.getBoundingClientRect();
                const tabs = Array.from(container.querySelectorAll('.nav-tab'));
                const rects = tabs.map((t) => {
                    const r = t.getBoundingClientRect();
                    return {
                        page: t.dataset.page || '',
                        view: t.dataset.view || '',
                        text: (t.textContent || '').trim(),
                        ariaLabel: t.getAttribute('aria-label') || '',
                        hasSvg: !!t.querySelector('svg'),
                        left: r.left,
                        right: r.right,
                        top: r.top,
                        bottom: r.bottom,
                        width: r.width,
                        height: r.height,
                    };
                });
                return {
                    count: tabs.length,
                    containerRect: { left: cRect.left, right: cRect.right, top: cRect.top, bottom: cRect.bottom, width: cRect.width, height: cRect.height },
                    containerOverflowX: container.scrollWidth - container.clientWidth,
                    docOverflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                    rects,
                };
            }"""
        )
        self.assertNotIn("error", geo, f"[{label}] {geo}")
        self.assertEqual(geo["count"], 4, f"[{label}] expected 4 top-level tabs, got {geo}")
        self.assertEqual(
            [r["page"] for r in geo["rects"]],
            ["threads", "inbox", "command", "settings"],
            f"[{label}] unexpected tab order: {geo['rects']}",
        )
        self.assertTrue(geo["rects"][3]["hasSvg"], f"[{label}] Settings tab must render gear icon SVG")
        self.assertEqual(geo["rects"][3]["ariaLabel"], "Settings", f"[{label}] Settings icon needs aria-label")

        first_top = geo["rects"][0]["top"]
        c_rect = geo["containerRect"]
        for i, r in enumerate(geo["rects"]):
            self.assertGreater(r["width"], 24, f"[{label}] tab {i} too narrow: {r}")
            self.assertGreater(r["height"], 20, f"[{label}] tab {i} too short: {r}")
            self.assertLessEqual(
                abs(r["top"] - first_top),
                2.0,
                f"[{label}] tab {i} wrapped onto another row! first_top={first_top} tab={r}",
            )
            self.assertGreaterEqual(r["left"], c_rect["left"] - 1.5, f"[{label}] tab {i} clipped left: {r}")
            self.assertLessEqual(r["right"], c_rect["right"] + 1.5, f"[{label}] tab {i} clipped right: {r}")
            if i > 0:
                prev = geo["rects"][i - 1]
                self.assertLessEqual(
                    prev["right"],
                    r["left"] + 1.5,
                    f"[{label}] tab {i-1} and {i} overlapped: prev={prev} cur={r}",
                )
        self.assertLessEqual(geo["containerOverflowX"], 1, f"[{label}] #navTabs horizontal overflow: {geo}")
        self.assertLessEqual(geo["docOverflowX"], 1, f"[{label}] document horizontal overflow: {geo}")

    def test_responsive_single_row_nav_across_viewports_and_themes(self):
        viewports = [
            ("desktop-1440", 1440, 900, False),
            ("ipad-768", 768, 1024, True),
            ("mobile-390", 390, 844, True),
        ]
        with sync_playwright() as p:
            browser = launch_chromium_hermetic(p, headless=True)
            try:
                for theme in ("dark", "light"):
                    for vp_name, width, height, is_drawer in viewports:
                        label = f"{theme}/{vp_name}"
                        ctx = browser.new_context(viewport={"width": width, "height": height})
                        if theme == "light":
                            ctx.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                        page = ctx.new_page()
                        page_errors = []
                        bad_http = []
                        page.on("pageerror", lambda e: page_errors.append(str(e)))
                        page.on("response", lambda r: bad_http.append(f"{r.status} {r.url}") if r.status >= 400 else None)
                        try:
                            page.goto(self.base_url + "/", wait_until="domcontentloaded")
                            page.wait_for_selector("#navTabs", state="attached", timeout=20000)
                            if theme == "light":
                                page.evaluate(LIGHT_THEME_EVALUATE)
                            if is_drawer:
                                # Ensure mobile/tablet sidebar drawer is expanded so #navTabs is laid out visibly.
                                is_collapsed = page.evaluate(
                                    "() => document.getElementById('appRoot').classList.contains('sidebar-collapsed')"
                                )
                                if is_collapsed:
                                    page.click("#expandSidebarBtn")
                                    page.wait_for_timeout(250)
                            page.wait_for_selector("#navTabs .nav-tab", state="visible", timeout=10000)
                            self._assert_single_row_nav(page, label)

                            # Verify WCAG AA contrast on active and inactive nav tabs at every viewport & theme.
                            ratios = page.evaluate(
                                CONTRAST_CHECK_JS,
                                ['#navTabs .nav-tab.active', '#navTabs .nav-tab[data-page="command"]'],
                            )
                            self.assertGreaterEqual(
                                ratios.get("#navTabs .nav-tab.active", 0),
                                4.5,
                                f"[{label}] active nav-tab contrast fail: {ratios}",
                            )
                            self.assertGreaterEqual(
                                ratios.get('#navTabs .nav-tab[data-page="command"]', 0),
                                4.5,
                                f"[{label}] inactive nav-tab contrast fail: {ratios}",
                            )
                            self.assertEqual(page_errors, [], f"[{label}] page_errors={page_errors}")
                            self.assertEqual(bad_http, [], f"[{label}] bad_http={bad_http}")
                        finally:
                            ctx.close()
            finally:
                browser.close()

    def test_four_sidebars_command_subpages_settings_no_double_sidebar_and_deeplinks(self):
        with sync_playwright() as p:
            browser = launch_chromium_hermetic(p, headless=True)
            try:
                for theme in ("dark", "light"):
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                    if theme == "light":
                        ctx.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                    page = ctx.new_page()
                    page_errors = []
                    console_errors = []
                    bad_http = []
                    page.on("pageerror", lambda e: page_errors.append(str(e)))
                    page.on(
                        "console",
                        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                    )
                    page.on("response", lambda r: bad_http.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                    try:
                        page.goto(self.base_url + "/", wait_until="domcontentloaded")
                        page.wait_for_selector("#sessionList .session-item", timeout=20000)
                        if theme == "light":
                            page.evaluate(LIGHT_THEME_EVALUATE)

                        # 1) Threads page & sidebar active; other 3 sidebars hidden.
                        self.assertEqual(
                            page.evaluate("() => document.getElementById('appSidebar').dataset.activePage"),
                            "threads",
                        )
                        self.assertTrue(page.locator("#threadsSidebarPane").is_visible())
                        self.assertFalse(page.locator("#inboxSidebarPane").is_visible())
                        self.assertFalse(page.locator("#commandSidebarPane").is_visible())
                        self.assertFalse(page.locator("#settingsSidebarPane").is_visible())

                        # 2) Switch to Inbox -> Inbox sidebar + #inboxView active, zero stranded Threads chrome.
                        page.click('#navTabs [data-view="inbox"]')
                        page.wait_for_selector("#inboxView.open", timeout=10000)
                        self.assertTrue(page.locator("#inboxSidebarPane").is_visible())
                        self.assertFalse(page.locator("#threadsSidebarPane").is_visible())
                        self.assertFalse(page.locator("#commandSidebarPane").is_visible())
                        self.assertFalse(page.locator("#settingsSidebarPane").is_visible())

                        # Verify Inbox filter facets are present & interactive for wp-dop.2.
                        for ftype in ("all", "html", "image", "pdf", "markdown"):
                            self.assertTrue(
                                page.locator(f'#inboxTypeFilters [data-inbox-type="{ftype}"]').is_visible(),
                                f"[{theme}] missing inbox filter chip {ftype}",
                            )
                        page.click('#inboxTypeFilters [data-inbox-type="html"]')
                        self.assertEqual(
                            page.locator('#inboxTypeFilters [data-inbox-type="html"]').get_attribute("aria-pressed"),
                            "true",
                        )
                        page.click('#inboxUnreadToggle [data-inbox-read="unread"]')
                        self.assertEqual(
                            page.locator('#inboxUnreadToggle [data-inbox-read="unread"]').get_attribute("aria-pressed"),
                            "true",
                        )
                        self.assertTrue(page.locator("#inboxProjectFilter").is_visible())

                        inbox_ratios = page.evaluate(
                            CONTRAST_CHECK_JS,
                            [
                                "#inboxTypeFilters .inbox-chip.active",
                                "#inboxView .inbox-empty-card h2",
                                "#inboxView .inbox-empty-card p",
                            ],
                        )
                        for sel, val in inbox_ratios.items():
                            self.assertGreaterEqual(val, 4.5, f"[{theme}] inbox contrast fail: {sel}={val}")

                        # 3) Switch to Command -> Command sidebar + all 5 subpages + uniform breadcrumbs.
                        page.click('#navTabs [data-view="command"]')
                        page.wait_for_selector("#commandSidebarPane", state="visible", timeout=10000)
                        self.assertFalse(page.locator("#threadsSidebarPane").is_visible())
                        self.assertFalse(page.locator("#inboxSidebarPane").is_visible())
                        self.assertFalse(page.locator("#settingsSidebarPane").is_visible())

                        nav_order = page.evaluate(
                            """() => Array.from(document.querySelectorAll('#commandSidebar [data-command-view]')).map(b => b.dataset.commandView)"""
                        )
                        self.assertEqual(
                            nav_order,
                            # wp-06a.22: Tasks/Projects/Usage core first, then the
                            # collapsible Agent Ops group (Performance, Schedule, Memory).
                            ["tasks", "projects", "usage", "performance", "schedules", "memory"],
                            f"[{theme}] unexpected Command nav order: {nav_order}",
                        )

                        # wp-06a.22: in the Standard default the Agent Ops group is
                        # collapsed; expand it once so its nav items stay clickable.
                        agent_ops_toggle = page.locator("#commandAgentOpsToggle")
                        if (
                            agent_ops_toggle.is_visible()
                            and agent_ops_toggle.get_attribute("aria-expanded") == "false"
                        ):
                            agent_ops_toggle.click()

                        subpages = [
                            ("tasks", "#tasksView", "Tasks"),
                            ("performance", "#performanceView", "Performance"),
                            ("usage", "#usageView", "Usage"),
                            ("schedules", "#schedulesView", "Schedule"),  # wp-06a.22: renamed from "Cron"
                            ("memory", "#memoryView", "Memory"),
                            ("projects", "#projectsView", "Projects"),
                        ]
                        for view_id, view_sel, crumb_title in subpages:
                            page.click(f'#commandSidebar [data-command-view="{view_id}"]')
                            page.wait_for_selector(f"{view_sel}.open", timeout=15000)
                            crumb_sel = f'{view_sel} [data-command-breadcrumb="{view_id}"]'
                            self.assertTrue(
                                page.locator(crumb_sel).is_visible(),
                                f"[{theme}] missing breadcrumb on {view_id}",
                            )
                            crumb_text = page.locator(f"{crumb_sel} .command-breadcrumb-trail").inner_text()
                            self.assertIn("Command", crumb_text, f"[{theme}] breadcrumb missing 'Command': {crumb_text!r}")
                            self.assertIn(crumb_title, crumb_text, f"[{theme}] breadcrumb missing {crumb_title!r}: {crumb_text!r}")
                            self.assertEqual(
                                page.locator(f'#commandSidebar [data-command-view="{view_id}"]').get_attribute("aria-current"),
                                "page",
                            )

                        # Check Standalone pill active-first count on Tasks view.
                        page.click('#commandSidebar [data-command-view="tasks"]')
                        page.wait_for_selector('#beadsInitPills [data-epic-filter="standalone"]', timeout=15000)
                        standalone_meta = page.locator(
                            '#beadsInitPills [data-epic-filter="standalone"] .beads-init-pill-meta'
                        ).inner_text().strip()
                        self.assertIn("1 active", standalone_meta, f"[{theme}] expected active-first standalone pill: {standalone_meta!r}")
                        self.assertIn("2", standalone_meta, f"[{theme}] expected total standalone count: {standalone_meta!r}")

                        cmd_ratios = page.evaluate(
                            CONTRAST_CHECK_JS,
                            [
                                "#commandSidebar .command-nav-item.active .command-nav-label",
                                "#commandSidebar .command-nav-item.active .command-nav-sub",
                                "#commandQuickSettingsBtn",
                                '#tasksView [data-command-breadcrumb="tasks"] .command-breadcrumb-current',
                                '#tasksView [data-command-breadcrumb="tasks"] .command-crumb-btn',
                            ],
                        )
                        for sel, val in cmd_ratios.items():
                            self.assertGreaterEqual(val, 4.5, f"[{theme}] command contrast fail: {sel}={val}")

                        # 4) Settings quick-link -> Settings page with promoted sidebar & ZERO double sidebar!
                        page.click("#commandQuickSettingsBtn")
                        page.wait_for_selector("#settingsView.open", timeout=10000)
                        self.assertTrue(page.locator("#settingsSidebarPane").is_visible())
                        self.assertFalse(page.locator("#threadsSidebarPane").is_visible())
                        self.assertFalse(page.locator("#commandSidebarPane").is_visible())

                        settings_dom = page.evaluate(
                            """() => {
                                const navsTotal = document.querySelectorAll('#settingsNav').length;
                                const navInSidebar = !!document.querySelector('#settingsSidebarPane #settingsNav');
                                const navInMain = !!document.querySelector('#settingsView #settingsNav');
                                const searchInSidebar = !!document.querySelector('#settingsSidebarPane #settingsSearchBar');
                                const searchInMain = !!document.querySelector('#settingsView #settingsSearchBar');
                                const searchPos = getComputedStyle(document.getElementById('settingsSearchBar')).position;
                                return { navsTotal, navInSidebar, navInMain, searchInSidebar, searchInMain, searchPos };
                            }"""
                        )
                        self.assertEqual(settings_dom["navsTotal"], 1, f"[{theme}] {settings_dom}")
                        self.assertTrue(settings_dom["navInSidebar"], f"[{theme}] {settings_dom}")
                        self.assertFalse(settings_dom["navInMain"], f"[{theme}] double settings sidebar found! {settings_dom}")
                        self.assertTrue(settings_dom["searchInSidebar"], f"[{theme}] {settings_dom}")
                        self.assertFalse(settings_dom["searchInMain"], f"[{theme}] {settings_dom}")
                        self.assertEqual(settings_dom["searchPos"], "sticky", f"[{theme}] {settings_dom}")

                        # Verify Settings search + nav jump work from the promoted sidebar.
                        page.fill("#settingsSearchInput", "tailscale")
                        self.assertTrue(page.locator("#sec-lan-hub").is_visible())
                        self.assertFalse(page.locator("#sec-updates").is_visible())
                        page.click("#settingsSearchClearBtn")
                        self.assertTrue(page.locator("#sec-updates").is_visible())
                        page.click('#settingsNav [data-settings-jump="sec-quota"]')
                        self.assertTrue(
                            page.evaluate(
                                "() => document.querySelector('#settingsNav [data-settings-jump=\"sec-quota\"]').classList.contains('active')"
                            )
                        )

                        # 5) Deep links & hash routing — test BOTH fresh cold loads and hashchange
                        # (#tasks, #settings, #inbox, #command/memory, #bead=smoke-1).
                        for hash_frag, expected_page, expected_view_sel in [
                            ("#tasks", "command", "#tasksView.open"),
                            ("#settings", "settings", "#settingsView.open"),
                            ("#inbox", "inbox", "#inboxView.open"),
                            ("#command/memory", "command", "#memoryView.open"),
                            ("#bead=smoke-1", "command", "#beadShowView.open"),
                        ]:
                            page.goto("about:blank")
                            page.goto(self.base_url + "/" + hash_frag, wait_until="domcontentloaded")
                            if theme == "light":
                                page.evaluate(LIGHT_THEME_EVALUATE)
                            page.wait_for_selector(expected_view_sel, timeout=15000)
                            # Allow initial /api/sessions & /api/config to settle so they don't yank back to Threads.
                            page.wait_for_timeout(350)
                            self.assertTrue(
                                page.locator(expected_view_sel).is_visible(),
                                f"[{theme}] cold-load hash {hash_frag} did not stay on {expected_view_sel}",
                            )
                            got_page = page.evaluate("() => document.getElementById('appSidebar').dataset.activePage")
                            self.assertEqual(got_page, expected_page, f"[{theme}] hash {hash_frag} -> page={got_page}")

                        # Also verify live in-page hashchange navigation.
                        page.evaluate("() => { window.location.hash = '#tasks'; }")
                        page.wait_for_selector("#tasksView.open", timeout=10000)
                        page.evaluate("() => { window.location.hash = '#settings'; }")
                        page.wait_for_selector("#settingsView.open", timeout=10000)

                        self.assertEqual(page_errors, [], f"[{theme}] page_errors={page_errors}")
                        self.assertEqual(console_errors, [], f"[{theme}] console_errors={console_errors}")
                        self.assertEqual(bad_http, [], f"[{theme}] bad_http={bad_http}")
                    finally:
                        ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
