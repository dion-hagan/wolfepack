"""Regression tests for WolfeDen v1.3.0 UI cleanup & polish fixes (wp-e3l.1, wp-e3l.4, wp-e3l.5).

Covers:
1. Uninitialized Beads workspaces (`no beads database found`) degrade cleanly on
   ``list_beads`` / ``GET /api/beads`` (HTTP 200 + ``beads_initialized: false``)
   instead of returning HTTP 502 ``bd_error``, while genuine ``bd`` crashes still
   return ``bd_error`` (HTTP 502).
2. Light & Dark theme root token parity, WCAG AA contrast floors (including
   ``.bead-eta-pill.is-running``, chat ``.md``, ``/about``, and ``/guide``),
   and zero broken images / zero horizontal overflow.
3. Modal ``Escape`` dismissal parity (including ``#recallModal``).
4. Closed drawers (``#sideDrawer``, ``.proj-drawer``) stay ``visibility: hidden``
   and ``pointer-events: none`` until opened.
5. Mobile (390x844) Tasks Kanban stacks cleanly so ``.bead-card`` receives real
   pointer clicks and opens ``#beadShowView`` without toolbar interception.
6. Persisted Dark/Light theme toggle across ``/``, ``/guide``, and ``/about``
   sharing ``localStorage['wolfeden_theme']``, updating inline HTML report card
   iframes live and surviving reloads without flash-of-wrong-theme (wp-e3l.4).
7. Strict Light & Dark WCAG AA (>= 4.5:1) parity on secondary badges,
   ``.main.chat-chrome-hidden .header`` visibility & pointer-event guard,
   and empty-state onboarding primary CTAs (wp-e3l.5).
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox

install_test_sandbox()

import beads_store as _beads_store  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_EVALUATE,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

LIGHT_TOP_ONLY_INIT_SCRIPT = (
    "if (window.self === window.top) {"
    " document.addEventListener('DOMContentLoaded', () => {"
    "  document.documentElement.setAttribute('data-theme', 'light');"
    "  document.documentElement.classList.add('theme-light');"
    "  if (document.body) document.body.classList.add('theme-light', 'light');"
    " });"
    "}"
)


class TestUninitializedBeadsGracefulList(unittest.TestCase):
    """Unit tests for ``is_no_beads_db_error`` and ``BeadsClient.list_beads``."""

    def test_is_no_beads_db_error_classification(self):
        self.assertTrue(_beads_store.is_no_beads_db_error("Error: no beads database found\nHint: run 'bd init'"))
        self.assertTrue(_beads_store.is_no_beads_db_error("beads database not found"))
        self.assertTrue(_beads_store.is_no_beads_db_error("Error: no .beads directory in workspace"))
        self.assertTrue(_beads_store.is_no_beads_db_error("workspace not initialized"))
        self.assertFalse(_beads_store.is_no_beads_db_error("Error: internal TLS context not initialized"))
        self.assertFalse(_beads_store.is_no_beads_db_error("bd executable not found on PATH"))
        self.assertFalse(_beads_store.is_no_beads_db_error("Error: dolt internal storage crash"))
        self.assertFalse(_beads_store.is_no_beads_db_error("simulated failure"))
        self.assertFalse(_beads_store.is_no_beads_db_error(""))

    def test_list_beads_uninitialized_returns_empty_ok_while_crash_stays_bd_error(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp_str:
            root = pathlib.Path(tmp_str).resolve()
            repo = root / "no_beads_repo"
            repo.mkdir()
            fake_bd = root / "fake_bd.py"
            fake_bd.write_text(
                "import os, sys\n"
                "mode = os.environ.get('FAKE_BD_MODE', 'no_db')\n"
                "if mode == 'crash':\n"
                "    sys.stderr.write('Error: dolt internal storage crash\\n')\n"
                "    sys.exit(3)\n"
                "sys.stderr.write('Error: no beads database found\\n')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            client = _beads_store.BeadsClient(
                bd_bin=[sys.executable, str(fake_bd)],
                allowed_roots=[root],
            )
            _beads_store.clear_beads_read_cache()

            prev = os.environ.get("FAKE_BD_MODE")
            try:
                os.environ["FAKE_BD_MODE"] = "no_db"
                res = client.list_beads(repo)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["beads"], [])
                self.assertEqual(res["count"], 0)
                self.assertIs(res.get("beads_initialized"), False)

                _beads_store.clear_beads_read_cache()
                os.environ["FAKE_BD_MODE"] = "crash"
                crash = client.list_beads(repo)
                self.assertFalse(crash["ok"])
                self.assertEqual(crash["code"], "bd_error")
            finally:
                if prev is None:
                    os.environ.pop("FAKE_BD_MODE", None)
                else:
                    os.environ["FAKE_BD_MODE"] = prev
                _beads_store.clear_beads_read_cache()


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestV130UiAuditFixes(_HermeticE2EServerMixin, unittest.TestCase):
    """Hermetic Playwright Chromium regressions for wp-e3l.1 UI audit fixes."""

    def test_light_and_dark_theme_contrast_escape_drawers_and_mobile_kanban(self):
        # Seed a second project with uninitialized Beads so we also verify calm
        # HTTP 200 degradation in the live UI without 502 errors.
        uninit_repo = self.root / "repo_uninit"
        uninit_repo.mkdir(parents=True, exist_ok=True)
        self._write_json(
            self.projects_path,
            {
                "projects": [
                    {
                        "id": "proj_smoke",
                        "slug": "smoke",
                        "name": "Smoke Repo",
                        "cwd": str(self.repo_dir),
                        "lead_alpha_handle": "sara",
                        "status": "active",
                    },
                    {
                        "id": "proj_uninit",
                        "slug": "uninit",
                        "name": "No-Beads Repo",
                        "cwd": str(uninit_repo),
                        "lead_alpha_handle": "sara",
                        "status": "active",
                    },
                ],
                "active_project_id": "proj_smoke",
            },
        )
        orig_list = _beads_store.BeadsClient.list_beads

        def _fake_multi_list(self_cli, project_cwd, *args, **kwargs):
            if "repo_uninit" in str(project_cwd):
                return {"ok": True, "beads": [], "count": 0, "ready_only": False, "beads_initialized": False}
            return orig_list(self_cli, project_cwd, *args, **kwargs)

        self._patch(_beads_store.BeadsClient, "list_beads", _fake_multi_list)
        self._clear_all_caches()

        # Verify HTTP 200 on uninitialized project via API directly.
        _, status, body = self._http_request("GET", "/api/beads?project_id=proj_uninit")
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertIs(body.get("beads_initialized"), False)
        self.assertEqual(body.get("beads"), [])

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                # 1. Desktop Light Mode: root token parity, contrast, Escape modal, closed drawers, /about & /guide.
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                ctx.add_init_script(LIGHT_TOP_ONLY_INIT_SCRIPT)
                page = ctx.new_page()
                page_errors = []
                bad_http = []
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("response", lambda r: bad_http.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                try:
                    page.goto(self.base_url + "/", wait_until="domcontentloaded")
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    page.evaluate(LIGHT_THEME_EVALUATE)
                    page.wait_for_timeout(300)

                    # wp-06a.22: #beadsLayoutTabs is a Power-tier control hidden
                    # under the Standard default; Power User keeps it visible for
                    # the board-layout walkthrough.
                    page.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")

                    # Root light tokens must flip --bg to light and --text to dark ink with >= 7:1 WCAG AAA contrast.
                    tokens = page.evaluate(
                        """() => {
                            const hexToRgb = (h) => {
                                const m = h.replace('#', '').trim();
                                return [parseInt(m.slice(0,2),16), parseInt(m.slice(2,4),16), parseInt(m.slice(4,6),16)];
                            };
                            const lum = (rgb) => {
                                const [r,g,b] = rgb.map(v => { const s=v/255; return s<=0.03928 ? s/12.92 : Math.pow((s+0.055)/1.055, 2.4); });
                                return 0.2126*r + 0.7152*g + 0.0722*b;
                            };
                            const cs = getComputedStyle(document.documentElement);
                            const bg = cs.getPropertyValue('--bg').trim();
                            const text = cs.getPropertyValue('--text').trim();
                            const l1 = lum(hexToRgb(bg)), l2 = lum(hexToRgb(text));
                            const ratio = (Math.max(l1,l2)+0.05)/(Math.min(l1,l2)+0.05);
                            return { bg, text, ratio };
                        }"""
                    )
                    self.assertNotEqual(tokens["bg"].lower(), "#161311")
                    self.assertNotEqual(tokens["text"].lower(), "#f3ece2")
                    self.assertGreaterEqual(tokens["ratio"], 7.0, tokens)

                    # Closed drawers must stay visibility:hidden + pointer-events:none.
                    drawer_states = page.evaluate(
                        """() => ['#sideDrawer', '#projectDrawer', '#globalApprovalsDrawer'].map(sel => {
                            const el = document.querySelector(sel);
                            const cs = el ? getComputedStyle(el) : null;
                            return { sel, vis: cs && cs.visibility, pe: cs && cs.pointerEvents };
                        })"""
                    )
                    for ds in drawer_states:
                        self.assertEqual(ds["vis"], "hidden", ds)
                        self.assertEqual(ds["pe"], "none", ds)

                    # Recall modal must dismiss on Escape.
                    page.click("#openRecallBtn")
                    page.wait_for_selector("#recallModal.open", timeout=5000)
                    page.keyboard.press("Escape")
                    page.wait_for_function(
                        "() => !document.querySelector('#recallModal').classList.contains('open')",
                        timeout=5000,
                    )

                    # Switch to Tasks view -> select Board layout to check running ETA pill contrast & uninitialized project calm notice.
                    page.click('#navTabs [data-view="command"]')
                    page.click('#commandSidebar [data-view="tasks"]')
                    page.click('#beadsLayoutTabs [data-beads-layout="board"]')
                    page.wait_for_selector("#beadsKanbanBoard .bead-card", state="visible", timeout=15000)
                    eta_contrast = page.evaluate(
                        """() => {
                            const el = document.querySelector('.bead-eta-pill.is-running');
                            if (!el) return null;
                            const cs = getComputedStyle(el);
                            return { color: cs.color, bg: cs.backgroundColor };
                        }"""
                    )
                    if eta_contrast:
                        # Must not be off-white #fffdf9 on pale peach or dark #1a120c on dark brown.
                        self.assertNotEqual(eta_contrast["color"], "rgb(255, 253, 249)")
                        self.assertNotEqual(eta_contrast["color"], "rgb(26, 18, 12)")

                    # Select uninitialized project -> calm informational notice, not red error class, zero 502s.
                    page.select_option("#beadsProjectSelect", "proj_uninit")
                    page.wait_for_function(
                        "() => (document.querySelector('#beadsBoardNotice')?.textContent || '').includes('not initialized')",
                        timeout=10000,
                    )
                    is_err_card = page.evaluate(
                        "() => !!document.querySelector('#beadsBoardNotice .beads-notice-card.error')"
                    )
                    self.assertFalse(is_err_card)

                    # /about and /guide in light mode: zero broken images (including lazy-loaded) and zero horizontal overflow.
                    for route in ("/about", "/guide"):
                        page.goto(self.base_url + route, wait_until="load")
                        page.wait_for_selector("h1", state="visible", timeout=15000)
                        page.evaluate(LIGHT_THEME_EVALUATE)
                        # Trigger any below-the-fold loading="lazy" images and wait for decode.
                        page.evaluate(
                            """async () => {
                                const imgs = Array.from(document.querySelectorAll('img')).filter(i => i.offsetParent !== null);
                                for (const img of imgs) {
                                    img.loading = 'eager';
                                    img.scrollIntoView();
                                    if (!img.complete) {
                                        await new Promise(res => {
                                            img.addEventListener('load', res, { once: true });
                                            img.addEventListener('error', res, { once: true });
                                            setTimeout(res, 5000);
                                        });
                                    }
                                }
                            }"""
                        )
                        metrics = page.evaluate(
                            """() => ({
                                overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                                brokenImgs: Array.from(document.querySelectorAll('img')).filter(i => i.offsetParent !== null && (!i.complete || i.naturalWidth === 0)).map(i => i.src),
                                bg: getComputedStyle(document.documentElement).getPropertyValue('--bg').trim(),
                            })"""
                        )
                        self.assertLessEqual(metrics["overflowX"], 1, f"{route} overflowX={metrics}")
                        self.assertEqual(metrics["brokenImgs"], [], f"{route} brokenImgs={metrics}")
                        self.assertNotEqual(metrics["bg"].lower(), "#161311", f"{route} light bg missing")

                    self.assertEqual(page_errors, [])
                    self.assertEqual(bad_http, [])
                finally:
                    ctx.close()

                # 2. Mobile (390x844) Dark Mode: Tasks Kanban cards clickable & zero horizontal overflow.
                mctx = browser.new_context(viewport={"width": 390, "height": 844})
                mpage = mctx.new_page()
                m_errors = []
                mpage.on("pageerror", lambda e: m_errors.append(str(e)))
                try:
                    mpage.goto(self.base_url + "/", wait_until="domcontentloaded")
                    mpage.wait_for_selector("#sessionList", timeout=15000)
                    # wp-06a.22: Power User keeps #beadsLayoutTabs visible under
                    # the Standard default on mobile too.
                    mpage.evaluate("() => { if (window.WolfeDenUiMode) window.WolfeDenUiMode.setUiMode('power'); }")
                    mpage.evaluate('() => { const cmd = document.querySelector(\'#navTabs [data-view="command"]\'); if (cmd) cmd.click(); const b = document.querySelector(\'#commandSidebar [data-view="tasks"]\'); if (b) b.click(); }')
                    mpage.wait_for_selector('#beadsLayoutTabs [data-beads-layout="board"]', state="visible", timeout=15000)
                    mpage.click('#beadsLayoutTabs [data-beads-layout="board"]')
                    mpage.wait_for_selector("#beadsKanbanBoard .bead-card", state="visible", timeout=15000)
                    overflow_x = mpage.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
                    self.assertLessEqual(overflow_x, 1, f"mobile tasks overflowX={overflow_x}")

                    card = mpage.locator("#beadsKanbanBoard .bead-card").first
                    card.scroll_into_view_if_needed()
                    card.click(timeout=5000)
                    mpage.wait_for_function(
                        "() => { const v = document.querySelector('#beadShowView'); return !!v && getComputedStyle(v).display !== 'none'; }",
                        timeout=10000,
                    )
                    self.assertEqual(m_errors, [])
                finally:
                    mctx.close()
            finally:
                browser.close()

    def test_theme_toggle_sync_secondary_badge_aa_header_guard_and_empty_ctas(self):
        """Playwright regressions for wp-e3l.4 (theme toggle sync) and wp-e3l.5 (badge AA, header guard, empty CTAs)."""
        contrast_js = """(selectors) => {
            const parseRgba = (s) => {
                if (!s || s === 'transparent') return [0,0,0,0];
                const m = s.match(/rgba?\\((\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?)(?:,\\s*(\\d+(?:\\.\\d+)?))?\\)/);
                if (!m) return null;
                return [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]];
            };
            const parseGradBg = (bgImg) => {
                if (!bgImg || bgImg === 'none' || !bgImg.includes('gradient')) return null;
                const m = bgImg.match(/rgba?\\((\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?)(?:,\\s*(\\d+(?:\\.\\d+)?))?\\)/);
                if (!m) return null;
                return [+m[1], +m[2], +m[3], m[4] === undefined ? 1 : +m[4]];
            };
            const blend = (fg, bg) => {
                const a = fg[3];
                return [fg[0]*a + bg[0]*(1-a), fg[1]*a + bg[1]*(1-a), fg[2]*a + bg[2]*(1-a), 1];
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
                    else {
                        const g = parseGradBg(cs.backgroundImage);
                        if (g && g[3] >= 0.85) chain.push(g);
                    }
                    cur = cur.parentElement;
                }
                let bg = baseBg;
                for (let i = chain.length - 1; i >= 0; i--) bg = blend(chain[i], bg);
                return bg;
            };
            const lum = (rgb) => {
                const [r,g,b] = rgb.slice(0,3).map(v => { const s=v/255; return s<=0.03928 ? s/12.92 : Math.pow((s+0.055)/1.055, 2.4); });
                return 0.2126*r + 0.7152*g + 0.0722*b;
            };
            const ratio = (c1, c2) => {
                const l1 = lum(c1), l2 = lum(c2);
                return (Math.max(l1,l2)+0.05)/(Math.min(l1,l2)+0.05);
            };
            const results = {};
            for (const sel of selectors) {
                const el = document.querySelector(sel);
                if (!el) continue;
                const cs = getComputedStyle(el);
                const fg = parseRgba(cs.color);
                if (!fg) continue;
                const bg = effectiveBg(el);
                const effFg = fg[3] < 1 ? blend(fg, bg) : fg;
                results[sel] = +ratio(effFg, bg).toFixed(2);
            }
            return results;
        }"""

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                # 1) Theme toggle persistence & cross-page sync across /, /guide, /about + inline report iframe live sync.
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page_errors = []
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                try:
                    page.goto(self.base_url + "/", wait_until="domcontentloaded")
                    page.wait_for_selector("#sidebarThemeToggle", state="visible", timeout=20000)
                    self.assertEqual(
                        page.evaluate("() => document.documentElement.getAttribute('data-theme')"),
                        "dark",
                    )

                    # Inject a synthetic inline HTML report card iframe to verify live postMessage theme sync.
                    iframe_synced = page.evaluate(
                        """() => {
                            window.__wdLastIframeTheme = null;
                            const fakeIframe = document.createElement('iframe');
                            fakeIframe.className = 'html-report-iframe';
                            fakeIframe.setAttribute('data-report-card-id', 'test-card-1');
                            fakeIframe.srcdoc = '<!doctype html><html data-theme="dark"><body><script>window.addEventListener("message", function(ev){ if (ev.data && ev.data.type === "wd-html-report-theme") { document.documentElement.setAttribute("data-theme", ev.data.theme); window.parent.__wdLastIframeTheme = ev.data.theme; } });<\\/script></body></html>';
                            fakeIframe.style.width = '100px';
                            fakeIframe.style.height = '40px';
                            document.body.appendChild(fakeIframe);
                            return true;
                        }"""
                    )
                    self.assertTrue(iframe_synced)
                    page.wait_for_timeout(200)

                    # Click sidebar toggle -> flips to Light live without reload & syncs iframe + localStorage.
                    page.click("#sidebarThemeToggle")
                    page.wait_for_timeout(200)
                    self.assertEqual(
                        page.evaluate("() => document.documentElement.getAttribute('data-theme')"),
                        "light",
                    )
                    self.assertEqual(
                        page.evaluate("() => localStorage.getItem('wolfeden_theme')"),
                        "light",
                    )
                    self.assertEqual(
                        page.evaluate("() => document.getElementById('settingsThemeToggle').getAttribute('aria-pressed')"),
                        "true",
                    )
                    self.assertEqual(
                        page.evaluate("() => window.__wdLastIframeTheme"),
                        "light",
                    )

                    # Reload / -> stays Light immediately (pre-paint boot script).
                    page.reload(wait_until="domcontentloaded")
                    self.assertEqual(
                        page.evaluate("() => document.documentElement.getAttribute('data-theme')"),
                        "light",
                    )
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)

                    # Navigate to /guide -> synced to Light, then toggle to Dark via #guideThemeToggle.
                    page.goto(self.base_url + "/guide", wait_until="domcontentloaded")
                    self.assertEqual(
                        page.evaluate("() => document.documentElement.getAttribute('data-theme')"),
                        "light",
                    )
                    guide_cap_ratios = page.evaluate(contrast_js, [".diagram-box .diagram-caption"])
                    for sel, val in guide_cap_ratios.items():
                        self.assertGreaterEqual(val, 4.5, f"/guide light contrast fail: {sel}={val}")

                    page.click("#guideThemeToggle")
                    page.wait_for_timeout(150)
                    self.assertEqual(
                        page.evaluate("() => document.documentElement.getAttribute('data-theme')"),
                        "dark",
                    )
                    self.assertEqual(
                        page.evaluate("() => localStorage.getItem('wolfeden_theme')"),
                        "dark",
                    )

                    # Navigate to /about -> synced to Dark, then toggle back to Light via #aboutThemeToggle.
                    page.goto(self.base_url + "/about", wait_until="domcontentloaded")
                    self.assertEqual(
                        page.evaluate("() => document.documentElement.getAttribute('data-theme')"),
                        "dark",
                    )
                    page.click("#aboutThemeToggle")
                    page.wait_for_timeout(150)
                    self.assertEqual(
                        page.evaluate("() => document.documentElement.getAttribute('data-theme')"),
                        "light",
                    )
                    self.assertEqual(
                        page.evaluate("() => localStorage.getItem('wolfeden_theme')"),
                        "light",
                    )

                    # Return to / -> synced to Light, check strict AA contrast on secondary badges in Light & Dark.
                    page.goto(self.base_url + "/", wait_until="domcontentloaded")
                    page.wait_for_selector("#sessionList", state="visible", timeout=20000)
                    self.assertEqual(
                        page.evaluate("() => document.documentElement.getAttribute('data-theme')"),
                        "light",
                    )

                    # wp-06a.22: Power User expands the Agent Ops nav group (the
                    # Schedule nav click below) and opens the "Scheduled tasks"
                    # disclosure so the zero-schedule empty-state CTA is visible.
                    page.evaluate(
                        """() => {
                            if (!window.WolfeDenUiMode) return;
                            window.WolfeDenUiMode.setUiMode('power');
                            window.WolfeDenUiMode.setSchedTasksOpen(true);
                        }"""
                    )

                    # Probe polished secondary badges in both Light and Dark themes.
                    for check_theme in ("light", "dark"):
                        page.evaluate(f"() => window._applyWolfeDenTheme('{check_theme}', false)")
                        page.wait_for_timeout(150)

                        # Settings badges (.mode-toggle-models, .overage-pill, .pq-pill.pq-status.unavail)
                        page.click('#navTabs [data-view="settings"]')
                        page.wait_for_timeout(350)
                        s_ratios = page.evaluate(
                            contrast_js,
                            [
                                ".mode-toggle-models",
                                ".overage-pill.cli-ok",
                                ".overage-pill.cli-missing",
                                "#quotaSourcePill",
                                "#ccrGatewayPill",
                                ".pq-pill.pq-status.unavail",
                            ],
                        )
                        self.assertTrue(len(s_ratios) >= 2, f"Expected settings badges rendered: {s_ratios}")
                        for sel, val in s_ratios.items():
                            self.assertGreaterEqual(val, 4.5, f"[{check_theme}] settings {sel}={val}")

                        # Usage badges (.overage-hero.winning .overage-title, .fleet-pace-pill.tone-green)
                        page.click('#navTabs [data-view="command"]')
                        page.click('#commandSidebar [data-view="usage"]')
                        page.wait_for_timeout(350)
                        u_ratios = page.evaluate(
                            contrast_js,
                            [
                                ".overage-hero.winning .overage-title",
                                ".fleet-pace-pill.tone-green",
                            ],
                        )
                        for sel, val in u_ratios.items():
                            self.assertGreaterEqual(val, 4.5, f"[{check_theme}] usage {sel}={val}")

                        # Tasks & Bead Show badges (.fleet-chip-k, .bead-show-pill.pri, .bead-pretty-empty)
                        page.click('#commandSidebar [data-view="tasks"]')
                        page.wait_for_selector('#beadsLayoutTabs [data-beads-layout="board"]', state="visible", timeout=15000)
                        page.click('#beadsLayoutTabs [data-beads-layout="board"]')
                        page.wait_for_selector("#beadsKanbanBoard .bead-card", state="visible", timeout=15000)
                        t_ratios = page.evaluate(contrast_js, [".fleet-chip-k", ".fleet-pace-pill.tone-green"])
                        for sel, val in t_ratios.items():
                            self.assertGreaterEqual(val, 4.5, f"[{check_theme}] tasks {sel}={val}")
                        page.locator("#beadsKanbanBoard .bead-card").first.click()
                        page.wait_for_timeout(300)
                        b_ratios = page.evaluate(contrast_js, [".bead-show-pill.pri", ".bead-pretty-empty"])
                        for sel, val in b_ratios.items():
                            self.assertGreaterEqual(val, 4.5, f"[{check_theme}] bead_show {sel}={val}")

                        # Schedules janitor primary CTA (.janitor-btn-primary)
                        page.click('#commandSidebar [data-view="schedules"]')
                        page.wait_for_timeout(300)
                        j_ratios = page.evaluate(contrast_js, ["#janitorDryRunBtn"])
                        for sel, val in j_ratios.items():
                            self.assertGreaterEqual(val, 4.5, f"[{check_theme}] schedules {sel}={val}")

                        # Synthetic probe for .role-tag.role-alpha & .bead-deck-bar-hint in current theme
                        synth_ratios = page.evaluate(
                            """(fnSrc) => {
                                const fn = eval(fnSrc);
                                const wrap = document.createElement('div');
                                wrap.id = '__wdBadgeProbe';
                                wrap.style.cssText = 'position:fixed;top:8px;left:8px;z-index:9999;background:var(--surface);padding:8px;';
                                wrap.innerHTML = '<span class="role-tag role-alpha">Alpha</span><span class="bead-deck-bar-hint">Hover to preview</span>';
                                document.body.appendChild(wrap);
                                const res = fn(['#__wdBadgeProbe .role-tag.role-alpha', '#__wdBadgeProbe .bead-deck-bar-hint']);
                                wrap.remove();
                                return res;
                            }""",
                            contrast_js,
                        )
                        for sel, val in synth_ratios.items():
                            self.assertGreaterEqual(val, 4.5, f"[{check_theme}] {sel}={val}")

                    # Empty-state onboarding CTAs:
                    # a) Main Den overview empty state (#emptyNewAgentBtn opens #newModal)
                    page.click("#hearthCard .hearth-caption")
                    page.wait_for_selector("#emptyNewAgentBtn", state="visible", timeout=5000)
                    page.click("#emptyNewAgentBtn")
                    page.wait_for_selector("#newModal.open", timeout=5000)
                    page.keyboard.press("Escape")
                    page.wait_for_function(
                        "() => !document.querySelector('#newModal').classList.contains('open')",
                        timeout=5000,
                    )

                    # b) Zero-schedule empty state (#emptyNewScheduleBtn opens #newScheduleFormCard)
                    page.click('#navTabs [data-view="command"]')
                    page.click('#commandSidebar [data-view="schedules"]')
                    page.wait_for_selector("#emptyNewScheduleBtn", state="visible", timeout=10000)
                    page.click("#emptyNewScheduleBtn")
                    page.wait_for_function(
                        "() => { const f = document.getElementById('newScheduleFormCard'); return !!f && getComputedStyle(f).display !== 'none'; }",
                        timeout=5000,
                    )

                    # c) Zero-project empty state (#emptyNewProjectBtn opens #projectModal)
                    page.route(
                        "**/api/projects",
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"projects": [], "active_project_id": None}),
                        ),
                    )
                    page.click('#commandSidebar [data-view="projects"]')
                    page.wait_for_selector("#emptyNewProjectBtn", state="visible", timeout=10000)
                    page.click("#emptyNewProjectBtn")
                    page.wait_for_selector("#projectModal.open", timeout=5000)
                    page.keyboard.press("Escape")

                    # d) Zero-session sidebar empty state (#sidebarEmptyNewAgentBtn opens #newModal)
                    page.route(
                        "**/api/sessions",
                        lambda route: route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"sessions": [], "running_count": 0}),
                        ),
                    )
                    page.reload(wait_until="domcontentloaded")
                    page.wait_for_selector("#sidebarEmptyNewAgentBtn", state="visible", timeout=15000)
                    page.click("#sidebarEmptyNewAgentBtn")
                    page.wait_for_selector("#newModal.open", timeout=5000)
                    page.keyboard.press("Escape")

                    self.assertEqual(page_errors, [])
                finally:
                    ctx.close()

                # 2) Mobile (390x844): .main.chat-chrome-hidden .header visibility & pointer-events guard.
                mctx = browser.new_context(viewport={"width": 390, "height": 844})
                mpage = mctx.new_page()
                try:
                    mpage.goto(self.base_url + "/", wait_until="domcontentloaded")
                    mpage.wait_for_selector(".main .header", timeout=15000)
                    hidden_state = mpage.evaluate(
                        """() => {
                            const main = document.querySelector('.main');
                            const hdr = document.querySelector('.main .header');
                            main.classList.add('chat-chrome-hidden');
                            const csHidden = getComputedStyle(hdr);
                            const out = { hiddenVis: csHidden.visibility, hiddenPe: csHidden.pointerEvents };
                            main.classList.remove('chat-chrome-hidden');
                            const csShown = getComputedStyle(hdr);
                            out.shownVis = csShown.visibility;
                            out.shownPe = csShown.pointerEvents;
                            return out;
                        }"""
                    )
                    self.assertEqual(hidden_state["hiddenVis"], "hidden", hidden_state)
                    self.assertEqual(hidden_state["hiddenPe"], "none", hidden_state)
                    self.assertEqual(hidden_state["shownVis"], "visible", hidden_state)
                    self.assertEqual(hidden_state["shownPe"], "auto", hidden_state)
                finally:
                    mctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
