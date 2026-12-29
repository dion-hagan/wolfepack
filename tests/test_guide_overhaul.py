"""Hermetic unit, HTTP, structural, and Playwright tests for WolfeDen's 13-page /guide overhaul (wp-1tb.1)."""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
DOCS_DIR = ROOT / "docs"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
GUIDE_APP_JS = WOLFEDEN_DIR / "js" / "guide-app.js"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, launch_chromium_hermetic  # noqa: E402

install_test_sandbox()

import guide_content as _guide_content  # noqa: E402
import server as _server  # noqa: E402
from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

EXPECTED_ROUTES = (
    "home",
    "feature/pack-hierarchy",
    "feature/threads-workspace",
    "feature/projects-bridge",
    "feature/tasks-beads",
    "feature/usage-fleet",
    "feature/packs-failover",
    "feature/permissions",
    "feature/cron-absence",
    "feature/memory-skills",
    "feature/remote-updates",
    "glossary",
    "faq",
)

FEATURE_ROUTES = tuple(r for r in EXPECTED_ROUTES if r.startswith("feature/"))


class TestGuideContentParser(unittest.TestCase):
    """Unit tests for packages/wolfeden/guide_content.py."""

    def setUp(self) -> None:
        _guide_content.clear_guide_content_cache()

    def tearDown(self) -> None:
        _guide_content.clear_guide_content_cache()

    def test_parses_real_glossary_and_faq_docs(self) -> None:
        data = _guide_content.get_guide_content()
        self.assertTrue(data["ok"])
        self.assertRegex(data["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

        glossary = data["glossary"]
        self.assertFalse(glossary["missing"])
        self.assertGreaterEqual(len(glossary["categories"]), 5)
        self.assertGreaterEqual(len(glossary["terms"]), 40)

        by_slug = {t["slug"]: t for t in glossary["terms"]}
        for required_slug in (
            "kv-cache",
            "kv-thrash-risk",
            "tps",
            "alpha",
            "beta",
            "pup",
            "project-bridge",
            "tier-1-tier-2-tier-3-permissions",
            "context-compaction-vs-shift-handoff-vs-clear",
        ):
            self.assertIn(required_slug, by_slug, f"missing expected glossary slug: {required_slug}")

        kv_thrash = by_slug["kv-thrash-risk"]
        self.assertEqual(kv_thrash["term"], "KV Thrash Risk")
        self.assertIn("Slot 2 KV Thrash", kv_thrash["aliases"])
        self.assertIn("basalt_kv_thrash", kv_thrash["aliases"])
        self.assertTrue(kv_thrash["short_def"])
        self.assertLessEqual(len(kv_thrash["short_def"]), 240)
        self.assertTrue(kv_thrash["full_def"])
        self.assertNotIn("kv-thrash-risk", kv_thrash["see_also"])

        tps = by_slug["tps"]
        self.assertEqual(tps["term"], "TPS")
        self.assertIn("tok/s", tps["aliases"])

        bridge = by_slug["project-bridge"]
        self.assertIn("Inbox", bridge["full_def"])
        self.assertIn("Direct Dispatch", bridge["full_def"])

        faq = data["faq"]
        self.assertFalse(faq["missing"])
        self.assertGreaterEqual(len(faq["categories"]), 6)
        self.assertGreaterEqual(len(faq["entries"]), 12)

        for entry in faq["entries"]:
            self.assertTrue(entry["slug"])
            self.assertTrue(entry["question"])
            self.assertFalse(entry["question"].startswith('"'))
            self.assertTrue(entry["quick_fix"])
            self.assertTrue(entry["answer_md"])
            self.assertTrue(entry["blocks"])
            self.assertTrue(entry["category"])
            self.assertIsInstance(entry["tags"], list)

        # Fenced bash block in sync-skills FAQ must be preserved cleanly.
        sync_entries = [e for e in faq["entries"] if "sync-skills.py" in e["answer_md"]]
        self.assertEqual(len(sync_entries), 1)
        self.assertIn("```bash", sync_entries[0]["quick_fix"])

        self.assertEqual(data["counts"]["glossary_terms"], len(glossary["terms"]))
        self.assertEqual(data["counts"]["faq_entries"], len(faq["entries"]))

    def test_mtime_cache_hit_invalidation_and_mutation_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="guide-cache-") as tmp:
            tmp_dir = pathlib.Path(tmp)
            g_path = tmp_dir / "glossary.md"
            f_path = tmp_dir / "faq.md"
            g_path.write_text(
                "## 1. Metrics\n\n### Cache Probe (`CP`)\n- **Plain English:** Initial cache definition.\n",
                encoding="utf-8",
            )
            f_path.write_text(
                "## 1. Basics\n\n### \"How do I probe cache?\"\n- **Quick fix:** Run initial probe.\n",
                encoding="utf-8",
            )

            with mock.patch.object(
                _guide_content,
                "parse_glossary_md",
                wraps=_guide_content.parse_glossary_md,
            ) as mock_pg, mock.patch.object(
                _guide_content,
                "parse_faq_md",
                wraps=_guide_content.parse_faq_md,
            ) as mock_pf:
                first = _guide_content.get_guide_content(g_path, f_path)
                self.assertEqual(mock_pg.call_count, 1)
                self.assertEqual(mock_pf.call_count, 1)
                self.assertEqual(first["glossary"]["terms"][0]["short_def"], "Initial cache definition.")

                # Mutating returned payload must not poison cache.
                first["glossary"]["terms"][0]["short_def"] = "CORRUPTED"

                # Unchanged files -> strict cache hit (zero re-parse).
                second = _guide_content.get_guide_content(g_path, f_path)
                self.assertEqual(mock_pg.call_count, 1)
                self.assertEqual(mock_pf.call_count, 1)
                self.assertEqual(second["glossary"]["terms"][0]["short_def"], "Initial cache definition.")

                # Modify glossary file + bump mtime -> immediate invalidation & fresh parse.
                g_path.write_text(
                    "## 1. Metrics\n\n### Cache Probe (`CP`)\n- **Plain English:** Updated live definition with extra detail.\n",
                    encoding="utf-8",
                )
                st = g_path.stat()
                os.utime(g_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

                third = _guide_content.get_guide_content(g_path, f_path)
                self.assertEqual(mock_pg.call_count, 2)
                self.assertEqual(mock_pf.call_count, 2)
                self.assertIn("Updated live definition", third["glossary"]["terms"][0]["short_def"])

    def test_graceful_missing_file_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="guide-missing-") as tmp:
            tmp_dir = pathlib.Path(tmp)
            missing_g = tmp_dir / "no_glossary.md"
            missing_f = tmp_dir / "no_faq.md"

            both_missing = _guide_content.get_guide_content(missing_g, missing_f)
            self.assertTrue(both_missing["ok"])
            self.assertRegex(both_missing["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertTrue(both_missing["glossary"]["missing"])
            self.assertEqual(both_missing["glossary"]["terms"], [])
            self.assertTrue(both_missing["faq"]["missing"])
            self.assertEqual(both_missing["faq"]["entries"], [])
            self.assertEqual(both_missing["counts"]["glossary_terms"], 0)
            self.assertEqual(both_missing["counts"]["faq_entries"], 0)

            # Create only FAQ -> glossary stays missing=True, FAQ parses cleanly.
            missing_f.write_text(
                "## 1. Recovery\n\n### \"Still works without glossary?\"\n- **Quick fix:** Yes.\n",
                encoding="utf-8",
            )
            partial = _guide_content.get_guide_content(missing_g, missing_f)
            self.assertTrue(partial["ok"])
            self.assertTrue(partial["glossary"]["missing"])
            self.assertFalse(partial["faq"]["missing"])
            self.assertEqual(len(partial["faq"]["entries"]), 1)


class TestGuideHtmlStructureAndHygiene(unittest.TestCase):
    """Static verification of guide.html & js/guide-app.js structure, links, and syntax."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = GUIDE_HTML.read_bytes()
        cls.js_bytes = GUIDE_APP_JS.read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")

    def test_utf8_no_bom_and_lf_only(self) -> None:
        for path, raw in ((GUIDE_HTML, self.html_bytes), (GUIDE_APP_JS, self.js_bytes)):
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

    def test_node_check_inline_and_external_js(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        res_ext = subprocess.run([node, "--check", str(GUIDE_APP_JS)], capture_output=True, text=True)
        self.assertEqual(res_ext.returncode, 0, f"guide-app.js syntax error:\n{res_ext.stderr}")

        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        self.assertTrue(scripts)
        with tempfile.TemporaryDirectory(prefix="guide-node-") as tmp:
            tmp_js = pathlib.Path(tmp) / "guide-inline.js"
            tmp_js.write_text("\n;\n".join(scripts), encoding="utf-8")
            res_in = subprocess.run([node, "--check", str(tmp_js)], capture_output=True, text=True)
            self.assertEqual(res_in.returncode, 0, f"guide.html inline JS error:\n{res_in.stderr}")

    def test_all_13_routes_feature_templates_and_valid_glossary_links(self) -> None:
        nav_routes = re.findall(r'class="toc-link[^"]*"[^>]*data-route="([^"]+)"', self.html)
        page_routes = re.findall(r'class="guide-page[^"]*"[^>]*data-page="([^"]+)"', self.html)
        self.assertEqual(tuple(nav_routes), EXPECTED_ROUTES)
        self.assertEqual(tuple(page_routes), EXPECTED_ROUTES)

        # Extract each feature page HTML slice and check mandatory 5-part template artifacts.
        page_pattern = re.compile(
            r'<(section|article)\s+class="guide-page[^"]*"[^>]*data-page="([^"]+)"[^>]*>(.*?)</\1>',
            re.S,
        )
        pages_by_route = {m.group(2): m.group(3) for m in page_pattern.finditer(self.html)}
        for route in FEATURE_ROUTES:
            body = pages_by_route.get(route, "")
            self.assertTrue(body, f"missing page body for {route}")
            self.assertIn("<table", body, f"{route} missing Parameters & Settings <table>")
            self.assertIn("start-rec", body, f"{route} missing 'Where to Start' callout")
            self.assertIn("field-note", body, f"{route} missing 'What Has Personally Worked For Us' card")
            self.assertIn("diagram-box", body, f"{route} missing .diagram-box")

        # Every .term[data-term] slug and #glossary/<slug> / #feature/<slug> href must resolve cleanly.
        parsed = _guide_content.get_guide_content()
        valid_glossary_slugs = {t["slug"] for t in parsed["glossary"]["terms"]}
        valid_routes = set(EXPECTED_ROUTES)

        data_terms = re.findall(r'data-term="([^"]+)"', self.html)
        self.assertGreaterEqual(len(data_terms), 20, "expected rich inline .term[data-term] tooltips")
        bad_terms = [t for t in data_terms if t not in valid_glossary_slugs]
        self.assertEqual(bad_terms, [], f"broken data-term slugs in guide.html: {bad_terms}")

        for href in re.findall(r'href="#([^"]+)"', self.html):
            if href.startswith("glossary/"):
                slug = href.split("/", 1)[1]
                self.assertIn(slug, valid_glossary_slugs, f"broken #glossary/ link: #{href}")
            elif href.startswith("feature/"):
                self.assertIn(href, valid_routes, f"broken #feature/ link: #{href}")


class TestGuideContentHttpEndpoint(_HermeticE2EServerMixin, unittest.TestCase):
    """Hermetic HTTP tests for /guide, /js/guide-app.js, and /api/guide/content."""

    def test_http_guide_static_and_live_content_endpoint(self) -> None:
        # 1. GET /guide returns 200 UTF-8 HTML without BOM and LF endings.
        import urllib.request

        with urllib.request.urlopen(self.base_url + "/guide", timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            raw = resp.read()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", raw)
            self.assertIn(b'/js/guide-app.js', raw)

        # 2. GET /js/guide-app.js returns 200 JS.
        with urllib.request.urlopen(self.base_url + "/js/guide-app.js", timeout=10) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn("javascript", resp.headers.get("Content-Type", ""))
            self.assertIn(b"WolfeDenGuideApp", resp.read())

        # 3. GET /api/guide/content returns full live parsed schema.
        _, status, body = self._http_request("GET", "/api/guide/content")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertRegex(body["updated_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        self.assertFalse(body["glossary"]["missing"])
        self.assertFalse(body["faq"]["missing"])
        self.assertGreaterEqual(body["counts"]["glossary_terms"], 40)
        self.assertGreaterEqual(body["counts"]["faq_entries"], 12)

        # 4. Live pickup & missing-file fallback over HTTP when DOCS_DIR points to a temp folder.
        temp_docs = self.root / "temp_docs"
        temp_docs.mkdir(parents=True, exist_ok=True)
        g_file = temp_docs / "glossary.md"
        g_file.write_text(
            "## 1. Custom\n\n### Live Sync Term (`LST`)\n- **Plain English:** Loaded live via HTTP.\n",
            encoding="utf-8",
        )
        _guide_content.clear_guide_content_cache()
        self._patch(_server, "DOCS_DIR", temp_docs)

        _, status2, body2 = self._http_request("GET", "/api/guide/content")
        self.assertEqual(status2, 200)
        self.assertTrue(body2["ok"])
        self.assertFalse(body2["glossary"]["missing"])
        self.assertTrue(body2["faq"]["missing"])
        self.assertEqual(body2["glossary"]["terms"][0]["slug"], "live-sync-term")


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestGuideOverhaulPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """Hermetic Playwright Chromium Dark + Light & Mobile tests for /guide."""

    CONTRAST_JS = """(selectors) => {
        const parseRgba = (s) => {
            if (!s || s === 'transparent') return [0,0,0,0];
            const m = s.match(/rgba?\\((\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?),\\s*(\\d+(?:\\.\\d+)?)(?:,\\s*(\\d+(?:\\.\\d+)?))?\\)/);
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
                const c = parseRgba(getComputedStyle(cur).backgroundColor);
                if (c && c[3] > 0) chain.push(c);
                cur = cur.parentElement;
            }
            let bg = baseBg;
            for (let i = chain.length - 1; i >= 0; i--) bg = blend(chain[i], bg);
            return bg;
        };
        const lum = (rgb) => {
            const [r,g,b] = rgb.slice(0,3).map(v => {
                const s = v/255;
                return s <= 0.03928 ? s/12.92 : Math.pow((s+0.055)/1.055, 2.4);
            });
            return 0.2126*r + 0.7152*g + 0.0722*b;
        };
        const ratio = (c1, c2) => {
            const l1 = lum(c1), l2 = lum(c2);
            return (Math.max(l1,l2)+0.05)/(Math.min(l1,l2)+0.05);
        };
        const out = {};
        for (const sel of selectors) {
            const el = document.querySelector(sel);
            if (!el) continue;
            const fg = parseRgba(getComputedStyle(el).color);
            if (!fg) continue;
            const bg = effectiveBg(el);
            const effFg = fg[3] < 1 ? blend(fg, bg) : fg;
            out[sel] = +ratio(effFg, bg).toFixed(2);
        }
        return out;
    }"""

    def test_all_13_routes_search_tooltips_dark_light_and_mobile(self) -> None:
        parsed_api = _guide_content.get_guide_content()
        expected_glossary_count = str(parsed_api["counts"]["glossary_terms"])
        expected_faq_count = str(parsed_api["counts"]["faq_entries"])

        with sync_playwright() as p:
            browser = launch_chromium_hermetic(p, headless=True)
            try:
                # --- 1. Desktop (1440x900) Dark + Light ---
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page_errors: list[str] = []
                console_errors: list[str] = []
                bad_http: list[str] = []
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("response", lambda r: bad_http.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                try:
                    page.goto(self.base_url + "/guide", wait_until="networkidle")
                    page.wait_for_selector('.guide-page[data-page="home"].is-active h1', state="visible", timeout=15000)

                    # Live hydration badges match /api/guide/content counts.
                    page.wait_for_function(
                        "(exp) => document.getElementById('glossaryCountBadge')?.textContent === exp",
                        arg=expected_glossary_count,
                        timeout=10000,
                    )
                    self.assertEqual(
                        page.locator("#faqCountBadge").text_content(),
                        expected_faq_count,
                    )

                    # Visit every single one of the 13 routes and verify active page, rail link, breadcrumb, overflow, & images.
                    for idx, route in enumerate(EXPECTED_ROUTES, start=1):
                        page.click(f'.toc-link[data-route="{route}"]')
                        page.wait_for_selector(f'.guide-page[data-page="{route}"].is-active', state="visible", timeout=5000)
                        self.assertEqual(page.locator("#bcStep").text_content(), f"{idx} / 13")
                        self.assertTrue(
                            page.locator(f'.toc-link[data-route="{route}"]').evaluate("el => el.classList.contains('is-active')")
                        )
                        metrics = page.evaluate(
                            """async () => {
                                const imgs = Array.from(document.querySelectorAll('.guide-page.is-active img'));
                                for (const img of imgs) {
                                    img.loading = 'eager';
                                    if (!img.complete) {
                                        await new Promise(res => {
                                            img.addEventListener('load', res, { once: true });
                                            img.addEventListener('error', res, { once: true });
                                            setTimeout(res, 4000);
                                        });
                                    }
                                }
                                return {
                                    overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth,
                                    brokenImgs: imgs.filter(i => !i.complete || i.naturalWidth === 0).map(i => i.src),
                                };
                            }"""
                        )
                        self.assertLessEqual(metrics["overflowX"], 1, f"route #{route} overflowX={metrics}")
                        self.assertEqual(metrics["brokenImgs"], [], f"route #{route} brokenImgs={metrics}")

                    # Verify Glossary category filtering & live search (term + alias).
                    page.click('.toc-link[data-route="glossary"]')
                    page.wait_for_selector("#glossaryResults .glossary-card", state="visible", timeout=5000)
                    page.fill("#glossarySearchInput", "KV Thrash")
                    self.assertGreaterEqual(page.locator("#glossaryResults .glossary-card").count(), 1)
                    self.assertIn("KV Thrash Risk", page.locator("#glossaryResults .glossary-card").first.text_content())
                    page.fill("#glossarySearchInput", "basalt_kv_thrash")
                    self.assertEqual(page.locator("#glossaryResults .glossary-card").count(), 1)
                    page.fill("#glossarySearchInput", "")

                    # Verify FAQ search & expandable <details>.
                    page.click('.toc-link[data-route="faq"]')
                    page.wait_for_selector("#faqResults details.faq-card", state="visible", timeout=5000)
                    page.fill("#faqSearchInput", "403")
                    self.assertGreaterEqual(page.locator("#faqResults details.faq-card[open]").count(), 1)
                    page.fill("#faqSearchInput", "")

                    # Verify .term[data-term] hover tooltip + click deep-link to #glossary/<slug>.
                    page.click('.toc-link[data-route="feature/usage-fleet"]')
                    page.wait_for_selector('.guide-page[data-page="feature/usage-fleet"].is-active', state="visible")
                    term_loc = page.locator('.guide-page.is-active .term[data-term="kv-thrash-risk"]').first
                    term_loc.scroll_into_view_if_needed()
                    term_loc.hover()
                    page.wait_for_selector("#termTooltip.is-open", state="visible", timeout=5000)
                    tip_text = page.locator("#termTooltip").text_content() or ""
                    self.assertIn("KV Thrash Risk", tip_text)
                    self.assertIn("Open in Glossary", tip_text)

                    # Check WCAG AA contrast in Dark mode (including open tooltip & callouts).
                    dark_ratios = page.evaluate(
                        self.CONTRAST_JS,
                        [
                            ".guide-page.is-active h2",
                            ".guide-page.is-active .sec-summary",
                            ".guide-page.is-active .diagram-box .diagram-caption",
                            ".guide-page.is-active .callout.start-rec",
                            ".guide-page.is-active .callout.field-note",
                            "#termTooltip .term-popover-body",
                        ],
                    )
                    self.assertGreaterEqual(len(dark_ratios), 5, dark_ratios)
                    for sel, val in dark_ratios.items():
                        self.assertGreaterEqual(val, 4.5, f"[dark] contrast fail {sel}={val}")

                    # Toggle to Light mode -> check persistence & WCAG AA contrast.
                    page.click("#guideThemeToggle")
                    page.wait_for_timeout(150)
                    self.assertEqual(page.evaluate("() => document.documentElement.getAttribute('data-theme')"), "light")
                    self.assertEqual(page.evaluate("() => localStorage.getItem('wolfeden_theme')"), "light")

                    term_loc.hover()
                    page.wait_for_selector("#termTooltip.is-open", state="visible", timeout=5000)
                    light_ratios = page.evaluate(
                        self.CONTRAST_JS,
                        [
                            ".guide-page.is-active h2",
                            ".guide-page.is-active .sec-summary",
                            ".guide-page.is-active .diagram-box .diagram-caption",
                            ".guide-page.is-active .callout.start-rec",
                            ".guide-page.is-active .callout.field-note",
                            "#termTooltip .term-popover-body",
                        ],
                    )
                    self.assertGreaterEqual(len(light_ratios), 5, light_ratios)
                    for sel, val in light_ratios.items():
                        self.assertGreaterEqual(val, 4.5, f"[light] contrast fail {sel}={val}")

                    # Click .term[data-term="kv-thrash-risk"] -> deep-links straight to #glossary/kv-thrash-risk.
                    term_loc.click()
                    page.wait_for_selector('#glossary-term-kv-thrash-risk.is-highlighted', state="visible", timeout=5000)
                    self.assertEqual(page.evaluate("() => window.location.hash"), "#glossary/kv-thrash-risk")

                    # Verify Ctrl+K global search modal across pages, Glossary, and FAQ.
                    page.keyboard.press("Control+k")
                    page.wait_for_selector("#guideSearchModal.is-open", state="visible", timeout=5000)
                    page.fill("#guideSearchInput", "away from my desk")
                    page.wait_for_selector("#guideSearchResults .search-result", state="visible", timeout=5000)
                    res_text = page.locator("#guideSearchResults").text_content() or ""
                    self.assertIn("FAQ", res_text)
                    self.assertIn("lan hub", res_text.lower())

                    page.keyboard.press("Enter")
                    page.wait_for_function(
                        "() => !document.getElementById('guideSearchModal').classList.contains('is-open')",
                        timeout=5000,
                    )
                    self.assertTrue(page.evaluate("() => window.location.hash.startsWith('#faq/')"))
                    page.wait_for_selector('.guide-page[data-page="faq"].is-active details.faq-card[open]', state="visible", timeout=5000)

                    # Open Ctrl+K again and dismiss with Escape.
                    page.keyboard.press("Control+k")
                    page.wait_for_selector("#guideSearchModal.is-open", state="visible", timeout=5000)
                    page.keyboard.press("Escape")
                    page.wait_for_function(
                        "() => !document.getElementById('guideSearchModal').classList.contains('is-open')",
                        timeout=5000,
                    )

                    self.assertEqual(page_errors, [], f"page errors: {page_errors}")
                    self.assertEqual(console_errors, [], f"console errors: {console_errors}")
                    self.assertEqual(bad_http, [], f"bad HTTP responses: {bad_http}")
                finally:
                    ctx.close()

                # --- 2. Mobile (390x844) ---
                mctx = browser.new_context(viewport={"width": 390, "height": 844})
                mpage = mctx.new_page()
                m_page_errors: list[str] = []
                m_console_errors: list[str] = []
                m_bad_http: list[str] = []
                mpage.on("pageerror", lambda e: m_page_errors.append(str(e)))
                mpage.on("console", lambda m: m_console_errors.append(m.text) if m.type == "error" else None)
                mpage.on("response", lambda r: m_bad_http.append(f"{r.status} {r.url}") if r.status >= 400 else None)

                try:
                    mpage.goto(self.base_url + "/guide", wait_until="networkidle")
                    mpage.wait_for_selector('.guide-page[data-page="home"].is-active h1', state="visible", timeout=15000)

                    # Verify mobile drawer opens, navigates cleanly, and auto-closes.
                    mpage.click("#tocToggleBtn")
                    mpage.wait_for_selector("#tocRail.is-open", state="visible", timeout=5000)
                    mpage.click('.toc-link[data-route="feature/usage-fleet"]')
                    mpage.wait_for_selector('.guide-page[data-page="feature/usage-fleet"].is-active', state="visible", timeout=5000)
                    self.assertFalse(mpage.evaluate("() => document.getElementById('tocRail').classList.contains('is-open')"))

                    # Check zero horizontal overflow across key mobile pages (including parameter table page, glossary, FAQ).
                    for route in ("home", "feature/usage-fleet", "feature/permissions", "glossary", "faq"):
                        mpage.evaluate(f"() => {{ window.location.hash = '#{route}'; }}")
                        mpage.wait_for_selector(f'.guide-page[data-page="{route}"].is-active', state="visible", timeout=5000)
                        overflow = mpage.evaluate("() => document.documentElement.scrollWidth - document.documentElement.clientWidth")
                        self.assertLessEqual(overflow, 1, f"mobile #{route} overflowX={overflow}")

                    # Mobile search button opens Ctrl+K palette cleanly.
                    mpage.click("#mobileSearchBtn")
                    mpage.wait_for_selector("#guideSearchModal.is-open", state="visible", timeout=5000)
                    mpage.fill("#guideSearchInput", "failover")
                    mpage.wait_for_selector("#guideSearchResults .search-result", state="visible", timeout=5000)
                    mpage.locator("#guideSearchResults .search-result").first.click()
                    mpage.wait_for_function(
                        "() => !document.getElementById('guideSearchModal').classList.contains('is-open')",
                        timeout=5000,
                    )

                    self.assertEqual(m_page_errors, [], f"mobile page errors: {m_page_errors}")
                    self.assertEqual(m_console_errors, [], f"mobile console errors: {m_console_errors}")
                    self.assertEqual(m_bad_http, [], f"mobile bad HTTP: {m_bad_http}")
                finally:
                    mctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
