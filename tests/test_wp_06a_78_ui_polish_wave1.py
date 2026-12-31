#!/usr/bin/env python3
"""Hermetic tests for wp-06a.78: WolfeDen UI/UX Polish Sprint — Wave 1.

Covers:
1. Asset hygiene (LF, no BOM, node --check, index.html wiring, zero DOM deletion).
2. Pure JS helpers in packages/wolfeden/js/ui-polish-wave1.js.
3. avatar_routes.py `available_handles` + preserved 404 contract on `?meta=1`
   and zero-404 prefetch guard in alpha-self-pfp.js.
4. Guide version/count/nav sync, Themes copy & upward popover, Hue disclosure.
5. Full Playwright E2E across Desktop (1440x900), iPad (1024x768), and iOS
   (390x844) in both Dark and Light modes against a live hermetic server.
"""
from __future__ import annotations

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
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
GUIDE_JS = WOLFEDEN_DIR / "js" / "guide-app.js"
CSS_FILE = WOLFEDEN_DIR / "css" / "ui-polish-wave1.css"
JS_FILE = WOLFEDEN_DIR / "js" / "ui-polish-wave1.js"
THEMES_JS = WOLFEDEN_DIR / "js" / "themes.js"
HUE_JS = WOLFEDEN_DIR / "js" / "hue-lights-panel.js"
AVATAR_JS = WOLFEDEN_DIR / "js" / "alpha-self-pfp.js"

for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import avatar_pipeline as _ap  # noqa: E402
import avatar_routes as _ar  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Asset hygiene & JS syntax
# ---------------------------------------------------------------------------


class TestWave1AssetHygiene(unittest.TestCase):
    def test_wave1_assets_lf_no_bom_and_wired(self) -> None:
        for path in (CSS_FILE, JS_FILE, THEMES_JS, HUE_JS, AVATAR_JS, GUIDE_HTML, GUIDE_JS, INDEX_HTML):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} has CRLF")

        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/ui-polish-wave1.css">', html)
        self.assertIn('<script src="/js/ui-polish-wave1.js"></script>', html)
        # wp-06a.54 live checklists stay 100% intact.
        self.assertIn('<link rel="stylesheet" href="/css/live-checklists.css">', html)
        self.assertIn('<script src="/js/live-checklists.js"></script>', html)
        # Zero DOM deletion on key legacy IDs.
        for dom_id in (
            "hdrRestartBtn",
            "threadsInboxPeekStrip",
            "mentionChipsRow",
            "createProjectCard",
            "beadsInitiativeBar",
            "settingsNav",
            "janitorDryRunDefaultChk",
            "composerWrap",
            "replyInput",
        ):
            self.assertIn(f'id="{dom_id}"', html, f"DOM ID #{dom_id} must stay mounted")

    def test_js_syntax_passes_node_check(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        for path in (JS_FILE, THEMES_JS, HUE_JS, AVATAR_JS, GUIDE_JS):
            proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f"{path.name} failed node --check: {proc.stderr}")


# ---------------------------------------------------------------------------
# 2. Pure JS unit tests for ui-polish-wave1.js
# ---------------------------------------------------------------------------


class TestWave1PureHelpers(unittest.TestCase):
    def _run_node(self, body: str) -> dict:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node is not installed")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            sp = pathlib.Path(td) / "run.js"
            sp.write_text(body, encoding="utf-8", newline="\n")
            proc = subprocess.run([node, str(sp)], capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            return json.loads(proc.stdout.strip())

    def test_pure_helpers(self) -> None:
        res = self._run_node(
            f"""
            const w1 = require({json.dumps(JS_FILE.as_posix())});
            const out = {{
              tocStripped: [
                w1.stripLeadingTocNumber("0. Appearance & UI Mode"),
                w1.stripLeadingTocNumber("3. Smart Pack Advisor"),
                w1.stripLeadingTocNumber("12. Auto-Updates"),
                w1.stripLeadingTocNumber("Alpha Self-PFPs"),
              ],
              janitorDry: w1.computeJanitorSafetyCopy(true),
              janitorLive: w1.computeJanitorSafetyCopy(false),
              staleQuota: [
                w1.formatStaleQuotaText("0% used (stale)"),
                w1.formatStaleQuotaText("0.0% used · resets tomorrow (last cached)"),
                w1.formatStaleQuotaText("42% used (stale)"),
                w1.formatStaleQuotaText("0% used"),
              ],
              hueErr: w1.humanizeTechnicalError("hue binary not found: [WinError 2] The system cannot find the file specified"),
              gpuErr: w1.humanizeTechnicalError("Basalt GPU request timed out after 120s"),
              plainErr: w1.humanizeTechnicalError("Invalid project name"),
              roChecks: [
                w1.isReadOnlyIdeTranscript({{ id: "antigravity:abc-123" }}),
                w1.isReadOnlyIdeTranscript({{ source: "antigravity", canReply: false }}),
                w1.isReadOnlyIdeTranscript({{ id: "claude:xyz", canReply: true, placeholder: "Message..." }}),
              ],
              popDesktop: w1.computeUpwardPopoverPosition({{ left: 180, top: 820, bottom: 850 }}, 292, 380, 1440, 900),
              popTablet: w1.computeUpwardPopoverPosition({{ left: 140, top: 700, bottom: 730 }}, 292, 380, 1024, 768),
              popMobile: w1.computeUpwardPopoverPosition({{ left: 100, top: 780, bottom: 816 }}, 292, 380, 390, 844),
              truncHtml: w1.buildTruncatedDisclosureHtml("2281"),
              imgFallback: w1.formatBrokenImageFallback("Architecture Diagram", "assets/arch.png"),
            }};
            console.log(JSON.stringify(out));
            """
        )
        self.assertEqual(
            res["tocStripped"],
            ["Appearance & UI Mode", "Smart Pack Advisor", "Auto-Updates", "Alpha Self-PFPs"],
        )
        self.assertIn("dry-run only", res["janitorDry"]["text"].lower())
        self.assertEqual(res["janitorDry"]["modeLabel"], "Dry-Run Default")
        self.assertIn("live cleanup", res["janitorLive"]["text"].lower())
        self.assertEqual(res["janitorLive"]["modeLabel"], "Live Cleanup")
        self.assertEqual(
            res["staleQuota"],
            ["Unknown (stale)", "Unknown (stale)", "42% used (stale)", "0% used"],
        )
        self.assertTrue(res["hueErr"]["isHumanized"])
        self.assertNotIn("WinError 2", res["hueErr"]["summary"])
        self.assertIn("WinError 2", res["hueErr"]["details"])
        self.assertTrue(res["gpuErr"]["isHumanized"])
        self.assertFalse(res["plainErr"]["isHumanized"])
        self.assertEqual(res["roChecks"], [True, True, False])
        for key, vh in (("popDesktop", 900), ("popTablet", 768), ("popMobile", 844)):
            pos = res[key]
            self.assertEqual(pos["placement"], "top")
            self.assertGreaterEqual(pos["top"], 8)
            self.assertLessEqual(pos["top"] + 380, vh - 8)
            self.assertGreaterEqual(pos["left"], 8)
        self.assertIn("wd-truncated-disclosure", res["truncHtml"])
        self.assertIn("2281 bytes omitted", res["truncHtml"])
        self.assertEqual(res["imgFallback"], "Image unavailable: Architecture Diagram")


# ---------------------------------------------------------------------------
# 3. Copy sync & avatar_routes available_handles (no 404 console spam)
# ---------------------------------------------------------------------------


class _FakeHandler:
    def __init__(self) -> None:
        self.status = 0
        self.body = None

    def _json(self, status: int, body: dict) -> None:
        self.status = status
        self.body = body


class TestWave1CopyAndAvatarContract(unittest.TestCase):
    def test_guide_and_theme_and_hue_copy_synced(self) -> None:
        guide = GUIDE_HTML.read_text(encoding="utf-8")
        self.assertIn('<span class="ver-pill">v1.6.1</span>', guide)
        self.assertNotIn('<span class="ver-pill">v1.3</span>', guide)
        self.assertIn('id="glossaryCountBadge">90<', guide)
        self.assertNotIn("2. Smart Pack Advisor", guide)
        self.assertNotIn("3. Packs &amp; Failover", guide)
        self.assertNotIn("4. Routing &amp; Fallback", guide)
        self.assertIn("Command &rarr; Projects", guide)

        guide_js = GUIDE_JS.read_text(encoding="utf-8")
        self.assertNotIn("2. Smart Pack Advisor", guide_js)
        self.assertIn("Command → Projects", guide_js)

        themes_js = THEMES_JS.read_text(encoding="utf-8")
        self.assertIn("Six palettes with chat wallpapers", themes_js)
        self.assertNotIn("Five custom palettes", themes_js)
        self.assertIn('data-placement', themes_js)

        hue_js = HUE_JS.read_text(encoding="utf-8")
        self.assertIn("wd-error-disclosure", hue_js)
        self.assertIn("humanizeTechnicalError", hue_js)

    def test_avatar_config_exposes_available_handles_and_preserves_404(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            adir = pathlib.Path(td) / "avatars"
            adir.mkdir(parents=True, exist_ok=True)
            (adir / "wolfe.webp").write_bytes(b"RIFFxxxxWEBP")
            (adir / "sara.webp").write_bytes(b"RIFFxxxxWEBP")

            with mock.patch.object(_ap, "get_avatars_dir", return_value=adir), \
                 mock.patch.object(_ap, "get_avatar_config", return_value={"alpha_auto_pfp_enabled": True, "style_words": []}), \
                 mock.patch.object(_ap, "get_stale_style_handles", return_value=[]), \
                 mock.patch.object(_ap, "get_avatar_meta", return_value=None):
                h_cfg = _FakeHandler()
                matched = _ar.handle_get_avatar(h_cfg, "/api/alphas/avatar-config", ["api", "alphas", "avatar-config"], {})
                self.assertTrue(matched)
                self.assertEqual(h_cfg.status, 200)
                self.assertEqual(h_cfg.body["config"]["available_handles"], ["sara", "wolfe"])

                # Direct ?meta=1 probe still returns 404 (contract preserved for existing tests).
                h_404 = _FakeHandler()
                matched2 = _ar.handle_get_avatar(
                    h_404,
                    "/api/alphas/rook/avatar",
                    ["api", "alphas", "rook", "avatar"],
                    {"meta": ["1"]},
                )
                self.assertTrue(matched2)
                self.assertEqual(h_404.status, 404)

    def test_alpha_self_pfp_skips_404_fetch_when_available_handles_loaded(self) -> None:
        js_txt = AVATAR_JS.read_text(encoding="utf-8")
        self.assertIn("Array.isArray(_config.available_handles)", js_txt)
        self.assertIn("available_handles.indexOf(slug) === -1", js_txt)
        self.assertIn("available_handles.indexOf(USER_HANDLE) === -1", js_txt)


# ---------------------------------------------------------------------------
# 4. Playwright E2E across Desktop (1440x900), iPad (1024x768), iOS (390x844)
# ---------------------------------------------------------------------------


def _find_playwright():
    if "PLAYWRIGHT_BROWSERS_PATH" not in os.environ:
        default_ms = pathlib.Path.home() / "AppData" / "Local" / "ms-playwright"
        if default_ms.is_dir():
            os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(default_ms)
    try:
        from playwright.sync_api import sync_playwright
        return sync_playwright
    except Exception:
        return None


def _luminance(rgb_str: str) -> float:
    m = re.findall(r"[\d.]+", rgb_str or "")
    if len(m) < 3:
        return -1.0
    r, g, b = (float(m[0]) / 255.0, float(m[1]) / 255.0, float(m[2]) / 255.0)
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


class TestWave1PlaywrightE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        sync_pw = _find_playwright()
        if sync_pw is None:
            raise unittest.SkipTest("Playwright not installed")
        cls._sync_pw = staticmethod(sync_pw)

        import http.server
        import socketserver

        class _QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(WOLFEDEN_DIR), **kwargs)

            def do_GET(self):  # noqa: N802
                p = self.path.split("?")[0]
                if p == "/api/events":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    return
                if p == "/api/alphas/avatar-config":
                    data = json.dumps({
                        "ok": True,
                        "config": {
                            "alpha_auto_pfp_enabled": True,
                            "style_words": [],
                            "stale_style_handles": [],
                            "stale_style_count": 0,
                            "available_handles": [],
                        },
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if p.startswith("/api/"):
                    data = b'{"ok":true,"sessions":[],"projects":[],"alphas":[],"councils":[],"beads":[],"items":[],"schedules":[],"proposals":[],"nodes":[]}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if p == "/guide":
                    self.path = "/guide.html"
                elif p == "/":
                    self.path = "/index.html"
                super().do_GET()

            def log_message(self, format, *args):  # noqa: A002
                return

        class _ThreadedServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        cls._httpd = _ThreadedServer(("127.0.0.1", 0), _QuietHandler)
        cls._port = cls._httpd.server_address[1]
        cls._base_url = f"http://127.0.0.1:{cls._port}"
        cls._thread = threading.Thread(target=cls._httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "_httpd"):
            cls._httpd.shutdown()
            cls._httpd.server_close()

    def test_desktop_ipad_ios_dark_and_light(self) -> None:
        viewports = [
            ("desktop", 1440, 900),
            ("ipad", 1024, 768),
            ("ios", 390, 844),
        ]
        themes = ("dark", "light")

        with self._sync_pw() as p:
            browser = p.chromium.launch(headless=True)
            try:
                for vp_name, width, height in viewports:
                    for theme in themes:
                        with self.subTest(viewport=vp_name, theme=theme):
                            ctx = browser.new_context(viewport={"width": width, "height": height})
                            ctx.add_init_script(
                                f"try {{ localStorage.setItem('wolfeden_theme', '{theme}'); "
                                f"localStorage.removeItem('wolfeden.initiativesBarCollapsed'); "
                                f"localStorage.removeItem('wolfeden_color_theme'); }} catch (e) {{}}"
                            )
                            page = ctx.new_page()
                            page_errors = []
                            avatar_404s = []
                            page.on("pageerror", lambda e: page_errors.append(str(e)))
                            page.on(
                                "response",
                                lambda r: avatar_404s.append(r.url)
                                if ("/api/alphas/" in r.url and "avatar" in r.url and r.status == 404)
                                else None,
                            )

                            page.goto(f"{self._base_url}/", wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_timeout(450)

                            # 1. Zero horizontal overflow
                            overflow = page.evaluate(
                                "document.documentElement.scrollWidth - window.innerWidth"
                            )
                            self.assertLessEqual(
                                overflow, 1, f"{vp_name}/{theme} horizontal overflow: {overflow}px"
                            )

                            # 2. Restart button hidden in sidebar header, present in Settings
                            hdr_restart_display = page.evaluate(
                                "getComputedStyle(document.getElementById('hdrRestartBtn')).display"
                            )
                            self.assertEqual(hdr_restart_display, "none")
                            self.assertTrue(
                                page.evaluate("Boolean(document.getElementById('settingsRestartServerBtn'))")
                            )

                            # 3. Duplicate nav links & Inbox peek strip hidden, DOM IDs preserved
                            dup_hidden = page.evaluate(
                                """() => {
                                  const peek = document.getElementById('threadsInboxPeekStrip');
                                  const qlinks = Array.from(document.querySelectorAll('.command-quick-links'));
                                  const crumbs = Array.from(document.querySelectorAll('.command-breadcrumb-actions'));
                                  return {
                                    peekHidden: Boolean(peek && getComputedStyle(peek).display === 'none'),
                                    qlinksHidden: qlinks.length > 0 && qlinks.every(e => getComputedStyle(e).display === 'none'),
                                    crumbsHidden: crumbs.length > 0 && crumbs.every(e => getComputedStyle(e).display === 'none'),
                                  };
                                }"""
                            )
                            self.assertTrue(dup_hidden["peekHidden"])
                            self.assertTrue(dup_hidden["qlinksHidden"])
                            self.assertTrue(dup_hidden["crumbsHidden"])

                            # 4. Settings TOC has zero manual leading numbers
                            bad_toc = page.evaluate(
                                """() => Array.from(document.querySelectorAll('#settingsNav .settings-nav-item'))
                                  .map(b => b.textContent.trim())
                                  .filter(t => /^\\d+\\./.test(t))"""
                            )
                            self.assertEqual(bad_toc, [], f"Manual TOC numbers remain: {bad_toc}")

                            # 5. Create Project card collapsed & Initiatives bar collapsed by default
                            collapsed = page.evaluate(
                                """() => ({
                                  projDisplay: getComputedStyle(document.getElementById('createProjectCard')).display,
                                  initCollapsed: document.getElementById('beadsInitiativeBar').getAttribute('data-collapsed'),
                                })"""
                            )
                            self.assertEqual(collapsed["projDisplay"], "none")
                            self.assertEqual(collapsed["initCollapsed"], "true")

                            # 6. Light mode user bubble contrast + softened inline <code>
                            if theme == "light":
                                styles = page.evaluate(
                                    """() => {
                                      const host = document.getElementById('threadInner');
                                      const wrap = document.createElement('div');
                                      wrap.className = 'msg-user';
                                      wrap.innerHTML = '<div class="msg-body md">Check <code>server.py</code></div>';
                                      host.appendChild(wrap);
                                      const ucs = getComputedStyle(wrap);
                                      const bcs = getComputedStyle(wrap.querySelector('.msg-body'));
                                      const ccs = getComputedStyle(wrap.querySelector('code'));
                                      const out = { bg: ucs.backgroundColor, fg: bcs.color, codeBg: ccs.backgroundColor, codeColor: ccs.color };
                                      wrap.remove();
                                      return out;
                                    }"""
                                )
                                bg_lum = _luminance(styles["bg"])
                                fg_lum = _luminance(styles["fg"])
                                self.assertGreater(bg_lum, 0.70, f"Light user bubble too dark: {styles['bg']}")
                                self.assertLess(fg_lum, 0.15, f"Light user bubble text too light: {styles['fg']}")

                            # 7. Active mention popover collapsed behind quiet trigger + opens/closes
                            mention_state = page.evaluate(
                                """() => {
                                  const row = document.getElementById('mentionChipsRow');
                                  const trig = document.getElementById('wave1MentionTriggerBtn');
                                  row.innerHTML = '<button class="mention-chip" data-mention="wolfe">@wolfe</button>';
                                  row.style.display = 'flex';
                                  const before = getComputedStyle(row).display;
                                  trig.click();
                                  const afterOpen = getComputedStyle(row).display;
                                  trig.click();
                                  const afterClose = getComputedStyle(row).display;
                                  return { before, afterOpen, afterClose };
                                }"""
                            )
                            self.assertEqual(mention_state["before"], "none")
                            self.assertEqual(mention_state["afterOpen"], "flex")
                            self.assertEqual(mention_state["afterClose"], "none")

                            # 7b. Read-only Antigravity IDE transcript collapses composer into 1-line footer
                            ro_state = page.evaluate(
                                """() => {
                                  const wrap = document.getElementById('composerWrap');
                                  const inp = document.getElementById('replyInput');
                                  const footer = document.getElementById('wave1ReadonlyFooter');
                                  const box = wrap.querySelector('.composer-box');
                                  const origPh = inp.getAttribute('placeholder') || '';
                                  const origDis = inp.disabled;
                                  inp.disabled = true;
                                  inp.setAttribute('placeholder', 'Antigravity IDE transcripts are read-only.');
                                  return new Promise(resolve => {
                                    setTimeout(() => {
                                      const roWrap = wrap.classList.contains('is-ide-readonly');
                                      const footerDisp = getComputedStyle(footer).display;
                                      const boxDisp = getComputedStyle(box).display;
                                      inp.disabled = origDis;
                                      inp.setAttribute('placeholder', origPh);
                                      setTimeout(() => resolve({ roWrap, footerDisp, boxDisp }), 40);
                                    }, 40);
                                  });
                                }"""
                            )
                            self.assertTrue(ro_state["roWrap"])
                            self.assertEqual(ro_state["footerDisp"], "flex")
                            self.assertEqual(ro_state["boxDisp"], "none")

                            # 8. Safe Janitor copy syncs dynamically with toggle state
                            jcopy = page.evaluate(
                                """() => {
                                  const chk = document.getElementById('janitorDryRunDefaultChk');
                                  const el = document.getElementById('janitorSafetyCopy');
                                  chk.checked = true;
                                  chk.dispatchEvent(new Event('change', { bubbles: true }));
                                  const dryTxt = el.textContent;
                                  chk.checked = false;
                                  chk.dispatchEvent(new Event('change', { bubbles: true }));
                                  const liveTxt = el.textContent;
                                  return { dryTxt, liveTxt };
                                }"""
                            )
                            self.assertIn("dry-run only", jcopy["dryTxt"].lower())
                            self.assertIn("live cleanup", jcopy["liveTxt"].lower())

                            # 9. Theme popover opens cleanly within viewport bounds (desktop & ipad)
                            if width > 768:
                                pop_rect = page.evaluate(
                                    """() => {
                                      const btn = document.getElementById('sidebarColorThemeBtn');
                                      const pop = document.getElementById('colorThemePopover');
                                      if (!btn || !pop) return null;
                                      btn.click();
                                      const r = pop.getBoundingClientRect();
                                      const placement = pop.getAttribute('data-placement');
                                      btn.click();
                                      return { top: r.top, bottom: r.bottom, left: r.left, right: r.right, vh: window.innerHeight, vw: window.innerWidth, placement };
                                    }"""
                                )
                                if pop_rect:
                                    self.assertEqual(pop_rect["placement"], "top")
                                    self.assertGreaterEqual(pop_rect["top"], 0)
                                    self.assertLessEqual(pop_rect["bottom"], pop_rect["vh"])
                                    self.assertGreaterEqual(pop_rect["left"], 0)
                                    self.assertLessEqual(pop_rect["right"], pop_rect["vw"])

                            # 10. wp-06a.54 live checklists still loaded
                            self.assertTrue(
                                page.evaluate("Boolean(window.WolfeDenLiveChecklists)")
                            )
                            self.assertEqual(page_errors, [], f"Uncaught page errors: {page_errors}")
                            self.assertEqual(avatar_404s, [], f"Avatar 404 spam: {avatar_404s}")
                            ctx.close()
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
