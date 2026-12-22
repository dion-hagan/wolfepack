"""Hermetic tests for the WolfeDen custom color themes & chat wallpapers (wp-l4a.2).

Spec: docs/specs/custom-themes-v1-spec.md · Monolith freeze contract (wp-8zf.2):
all theme CSS/JS lives in ``packages/wolfeden/css/themes.css`` and
``packages/wolfeden/js/themes.js``; ``server.py`` carries a 1-line ``CSS_DIR``
constant and ``index.html`` only the tiny boot/link/delegation hooks.

Covers:
1. Build-time WebP assets: the 6 wallpapers exist, carry the ``RIFF....WEBP``
   magic and stay under 150 KB each.
2. Static routes over a real in-process ``WolfeDenServer`` on an ephemeral port:
   - ``/css/themes.css`` -> 200 ``text/css; charset=utf-8``, ``no-cache``,
     exact bytes from ``CSS_DIR``
   - ``/js/themes.js`` -> 200 ``application/javascript; charset=utf-8``
   - ``/assets/themes/<file>.webp`` -> 200 ``image/webp``,
     ``public, max-age=86400``, exact bytes from ``ASSETS_DIR/themes``
   - dynamic ``server.CSS_DIR`` monkeypatch compatibility
   - fencing: traversal and encoded traversal on ``/css/`` and
     ``/assets/themes/``, wrong extensions (``.js`` on /css/, ``.html`` on
     /assets/themes/), depth violations and foreign files -> never 200 and
     never a leak of ``server.py`` or the general asset root.
3. ``node --check`` on ``themes.js`` plus LF/no-BOM hygiene on every touched
   file.
4. Node.js behavioral tests of ``js/themes.js`` (UMD require against a mock
   DOM + mock localStorage): all 6 themes apply cleanly with the right
   ``data-color-theme``/``data-theme``, mock-storage persistence, base-scheme
   keys never clobbered by customs, ``getReportThemeTokens`` non-null for all 6
   with both card schemes (fresh copies) and null for default, WCAG 2.1
   contrast floors for all 6 palettes (text/bg >= 7.0, text/surface >= 7.0,
   accent/bg >= 4.5, muted/bg >= 4.5), Green Home Day <-> Rainy Night smart
   flip, boot() re-apply, normalize guards and headless picker idempotency.
5. Monolith guard: ``index.html`` links both new files and delegates the
   report-card tokens without embedding any theme CSS/JS block; ``server.py``
   carries the single ``CSS_DIR`` line.
"""
from __future__ import annotations

import http.client
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
CSS_FILE = WOLFEDEN_DIR / "css" / "themes.css"
JS_FILE = WOLFEDEN_DIR / "js" / "themes.js"
THEME_ASSETS_DIR = WOLFEDEN_DIR / "assets" / "themes"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
SERVER_PY = WOLFEDEN_DIR / "server.py"
ROUTES_STATIC_PY = WOLFEDEN_DIR / "routes_static.py"

WALLPAPERS = (
    "green-home-day.webp",
    "green-home-night.webp",
    "pink-room.webp",
    "hacker-terminal.webp",
    "christmas-den.webp",
    "kanagawa-wave.webp",
)

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import server as _server  # noqa: E402


class TestThemeWallpaperAssets(unittest.TestCase):
    """The 6 build-time WebP chat wallpapers shipped by wp-l4a.1."""

    def test_all_six_webp_assets_exist_are_valid_and_small(self):
        for name in WALLPAPERS:
            with self.subTest(asset=name):
                path = THEME_ASSETS_DIR / name
                self.assertTrue(path.is_file(), f"missing wallpaper {path}")
                raw = path.read_bytes()
                self.assertGreaterEqual(len(raw), 12, f"{name} too small for a WebP header")
                self.assertEqual(raw[0:4], b"RIFF", f"{name} missing RIFF header")
                self.assertEqual(raw[8:12], b"WEBP", f"{name} missing WEBP signature")
                self.assertLess(len(raw), 150 * 1024, f"{name} exceeds the 150 KB budget")


class TestThemeStaticRoutes(unittest.TestCase):
    """Real HTTP tests for the /css/ and /assets/themes/ routes and fencing."""

    @classmethod
    def setUpClass(cls):
        cls._log_patch = mock.patch.object(
            _server.WolfeDenHandler, "log_message", return_value=None
        )
        cls._log_patch.start()
        cls.httpd = _server.WolfeDenServer(("127.0.0.1", 0), _server.WolfeDenHandler)
        cls._thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls._thread.start()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        except Exception:
            pass
        cls._thread.join(timeout=5)
        cls._log_patch.stop()

    def _get_raw(self, raw_target: str):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
        try:
            conn.request("GET", raw_target)
            resp = conn.getresponse()
            body = resp.read()
            return (
                resp.status,
                resp.getheader("Content-Type") or "",
                resp.getheader("Cache-Control") or "",
                body,
            )
        finally:
            conn.close()

    def test_wallpaper_modes_render_and_mobile_modal_keeps_bottom_sheet(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")

        with sync_playwright() as playwright:
            if not pathlib.Path(playwright.chromium.executable_path).is_file():
                self.skipTest("Playwright Chromium is not installed")
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page.goto(f"http://127.0.0.1:{self.httpd.server_address[1]}/",
                          wait_until="domcontentloaded")
                page.wait_for_function("window.WolfeDenThemes && document.querySelector('.thread-scroll')")
                page.evaluate("WolfeDenThemes.applyColorTheme('green-day')")
                page.evaluate("""async () => {
                    const image = new Image();
                    image.src = WolfeDenThemes.THEMES['green-day'].bgAsset;
                    await image.decode();
                }""")
                scroll = page.locator(".thread-scroll")
                self.assertEqual(scroll.evaluate("e => getComputedStyle(e).backgroundColor"),
                                 "rgba(0, 0, 0, 0)")
                # Hide only foreground content to compare the real wallpaper pixels.
                page.add_style_tag(content=".thread-scroll > * { visibility: hidden !important; }")
                screenshots = []
                for mode, opacity in (("off", "0"), ("subtle", "0.16"), ("rich", "0.28")):
                    page.evaluate("mode => WolfeDenThemes.setBgOpacity(mode)", mode)
                    self.assertEqual(page.evaluate("""getComputedStyle(
                        document.querySelector('main.main'), '::before').opacity"""), opacity)
                    screenshots.append(scroll.screenshot(animations="disabled"))
                self.assertNotEqual(screenshots[0], screenshots[1])
                self.assertNotEqual(screenshots[1], screenshots[2])

                page.set_viewport_size({"width": 390, "height": 844})
                for theme in ("green-day", "default"):
                    page.evaluate("theme => WolfeDenThemes.applyColorTheme(theme)", theme)
                    self.assertEqual(page.locator(".modal").first.evaluate(
                        "e => getComputedStyle(e).borderRadius"), "16px 16px 0px 0px")
                self.assertNotEqual(scroll.evaluate("e => getComputedStyle(e).backgroundColor"),
                                    "rgba(0, 0, 0, 0)")
            finally:
                browser.close()

    def test_themes_css_served_with_css_content_type_and_no_cache(self):
        status, ctype, cache_ctrl, body = self._get_raw("/css/themes.css")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "text/css; charset=utf-8")
        self.assertIn("no-cache", cache_ctrl)
        self.assertEqual(body, CSS_FILE.read_bytes())

    def test_themes_js_served_with_js_content_type_and_no_cache(self):
        status, ctype, cache_ctrl, body = self._get_raw("/js/themes.js")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "application/javascript; charset=utf-8")
        self.assertIn("no-cache", cache_ctrl)
        self.assertEqual(body, JS_FILE.read_bytes())

    def test_all_six_theme_wallpapers_served_as_webp_with_day_cache(self):
        for name in WALLPAPERS:
            with self.subTest(asset=name):
                status, ctype, cache_ctrl, body = self._get_raw(f"/assets/themes/{name}")
                self.assertEqual(status, 200)
                self.assertEqual(ctype, "image/webp")
                self.assertEqual(cache_ctrl, "public, max-age=86400")
                self.assertEqual(body, (THEME_ASSETS_DIR / name).read_bytes())

    def test_css_dir_monkeypatch_is_honored_dynamically(self):
        with tempfile.TemporaryDirectory() as td:
            custom_dir = pathlib.Path(td)
            payload = b":root { --wd-probe: 1; }\n"
            (custom_dir / "probe.css").write_bytes(payload)
            with mock.patch.object(_server, "CSS_DIR", custom_dir):
                status, ctype, _cc, body = self._get_raw("/css/probe.css")
                self.assertEqual(status, 200)
                self.assertEqual(ctype, "text/css; charset=utf-8")
                self.assertEqual(body, payload)

    def test_css_route_fences_traversal_and_non_css_files(self):
        bad_targets = (
            "/css/../server.py",
            "/css/%2e%2e/server.py",
            "/css/..%2Fserver.py",
            "/css/themes.js",
            "/css/themes.css.map",
            "/css/sub/themes.css",
            "/css/",
            "/css/index.html",
            "/css/does-not-exist.css",
        )
        for target in bad_targets:
            with self.subTest(target=target):
                status, _ctype, _cc, body = self._get_raw(target)
                self.assertIn(status, (400, 403, 404), f"expected rejection for {target}, got {status}")
                self.assertNotIn(b"class WolfeDenHandler", body)
                self.assertNotIn(b"INDEX_HTML", body)

    def test_theme_asset_route_fences_traversal_foreign_files_and_extensions(self):
        bad_targets = (
            "/assets/themes/../wolf-favicon.svg",
            "/assets/themes/%2e%2e/wolf-favicon.svg",
            "/assets/themes/..%2Fwolf-favicon.svg",
            "/assets/themes/evil.html",
            "/assets/themes/evil.css",
            "/assets/themes/sub/pink-room.webp",
            "/assets/themes/wolf-favicon.svg",  # not inside themes/ -> fenced
            "/assets/themes/does-not-exist.webp",
        )
        for target in bad_targets:
            with self.subTest(target=target):
                status, _ctype, _cc, body = self._get_raw(target)
                self.assertIn(status, (400, 403, 404), f"expected rejection for {target}, got {status}")
                self.assertNotIn(b"class WolfeDenHandler", body)
                self.assertNotIn(b"RIFF", body)

    def test_general_asset_route_still_works_alongside_themes(self):
        # The pre-existing /assets/<name> two-segment route is untouched.
        status, ctype, _cc, _body = self._get_raw("/assets/wolf-favicon.svg")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "image/svg+xml")


class TestThemesJsSyntaxAndHygiene(unittest.TestCase):
    """node --check plus LF / no-BOM hygiene on every touched file."""

    def _node(self) -> str:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        return node

    def test_theme_files_are_utf8_no_bom_lf_only(self):
        targets = [
            CSS_FILE,
            JS_FILE,
            ROUTES_STATIC_PY,
            SERVER_PY,
            INDEX_HTML,
            pathlib.Path(__file__),
        ]
        for path in targets:
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file(), f"missing {path}")
                raw = path.read_bytes()
                self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} has UTF-8 BOM")
                self.assertNotIn(b"\r\n", raw, f"{path.name} uses CRLF line endings")
                raw.decode("utf-8")

    def test_themes_js_passes_node_check(self):
        node = self._node()
        proc = subprocess.run(
            [node, "--check", str(JS_FILE)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")


# ---------------------------------------------------------------------------
# Node.js behavioral harness (mock DOM + mock localStorage, UMD require)
# ---------------------------------------------------------------------------

_THEMES_NODE_HARNESS = r"""
const assert = require("assert");
const JS_PATH = process.argv[2];
const INDEX_PATH = process.argv[3];

function makeClassList() {
  const set = new Set();
  return {
    toggle: function (name, force) {
      if (force === undefined) force = !set.has(name);
      if (force) set.add(name); else set.delete(name);
      return force;
    },
    add: function (n) { set.add(n); },
    remove: function (n) { set.delete(n); },
    contains: function (n) { return set.has(n); },
  };
}

const attrs = Object.create(null);
const documentElement = {
  getAttribute: function (n) {
    return Object.prototype.hasOwnProperty.call(attrs, n) ? attrs[n] : null;
  },
  setAttribute: function (n, v) { attrs[n] = String(v); },
  classList: makeClassList(),
};
const bodyEl = { classList: makeClassList() };
const store = Object.create(null);
let metaContent = null;

globalThis.localStorage = {
  getItem: function (k) {
    return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null;
  },
  setItem: function (k, v) { store[k] = String(v); },
  removeItem: function (k) { delete store[k]; },
};
globalThis.document = {
  readyState: "loading", // autoInit registers a DOMContentLoaded listener (no-op mock)
  documentElement: documentElement,
  body: bodyEl,
  addEventListener: function () {},
  removeEventListener: function () {},
  querySelector: function (sel) {
    if (sel && String(sel).indexOf("theme-color") !== -1) {
      return { setAttribute: function (n, v) { if (n === "content") metaContent = v; } };
    }
    return null;
  },
  querySelectorAll: function () { return []; },
  getElementById: function () { return null; },
};
globalThis.window = { addEventListener: function () {}, innerWidth: 1280 };

const api = require(JS_PATH);
const CUSTOMS = ["green-day", "green-night", "pink-room", "hacker", "christmas", "kanagawa"];

/* --- registry & constants -------------------------------------------------- */
assert.deepStrictEqual(api.THEME_ORDER,
  ["default", "green-day", "green-night", "pink-room", "hacker", "christmas", "kanagawa"]);
assert.strictEqual(api.THEMES.default.id, "default");
const html = require("fs").readFileSync(INDEX_PATH, "utf8");
const bootMapMatch = html.match(/var WD_CT = (\{[^;]+\});/);
assert.ok(bootMapMatch, "missing pre-paint theme map");
const registryBootMap = Object.fromEntries(CUSTOMS.map(id => [
  id, [api.THEMES[id].scheme, api.THEMES[id].metaColor]
]));
assert.deepStrictEqual(JSON.parse(bootMapMatch[1]), registryBootMap);
assert.strictEqual(api.COLOR_THEME_KEY, "wolfeden_color_theme");
assert.strictEqual(api.BG_OPACITY_KEY, "wolfeden_theme_bg_opacity");
for (const id of CUSTOMS) {
  const def = api.THEMES[id];
  assert.ok(def && def.tokens, id + ": tokens missing");
  assert.ok(def.bgAsset && def.bgAsset.indexOf("/assets/themes/") === 0, id + ": bgAsset path");
  assert.ok(def.metaColor && /^#[0-9a-f]{6}$/i.test(def.metaColor), id + ": metaColor");
  assert.ok(def.scheme === "light" || def.scheme === "dark", id + ": scheme");
}
assert.strictEqual(api.THEMES["green-day"].bgAsset, "/assets/themes/green-home-day.webp");
assert.strictEqual(api.THEMES["green-night"].bgAsset, "/assets/themes/green-home-night.webp");
assert.strictEqual(api.THEMES["pink-room"].bgAsset, "/assets/themes/pink-room.webp");
assert.strictEqual(api.THEMES["hacker"].bgAsset, "/assets/themes/hacker-terminal.webp");
assert.strictEqual(api.THEMES["christmas"].bgAsset, "/assets/themes/christmas-den.webp");
assert.strictEqual(api.THEMES["kanagawa"].bgAsset, "/assets/themes/kanagawa-wave.webp");

/* --- normalizers (prototype-pollution safe) -------------------------------- */
assert.strictEqual(api.normalizeColorTheme("green-day"), "green-day");
assert.strictEqual(api.normalizeColorTheme(" default "), "default");
assert.strictEqual(api.normalizeColorTheme("default"), "default");
assert.strictEqual(api.normalizeColorTheme("bogus"), "default");
assert.strictEqual(api.normalizeColorTheme(null), "default");
assert.strictEqual(api.normalizeColorTheme(undefined), "default");
assert.strictEqual(api.normalizeColorTheme(""), "default");
assert.strictEqual(api.normalizeColorTheme("constructor"), "default");
assert.strictEqual(api.normalizeColorTheme("__proto__"), "default");
assert.strictEqual(api.normalizeBgOpacity("RICH"), "rich");
assert.strictEqual(api.normalizeBgOpacity("Off"), "off");
assert.strictEqual(api.normalizeBgOpacity("subtle"), "subtle");
assert.strictEqual(api.normalizeBgOpacity("garbage"), "subtle");
assert.strictEqual(api.normalizeBgOpacity(null), "subtle");

/* --- all 6 themes apply cleanly (fallback path: no _applyWolfeDenTheme) ---- */
for (const id of CUSTOMS) {
  const def = api.THEMES[id];
  const res = api.applyColorTheme(id);
  assert.strictEqual(res.theme, id, id + ": applied theme");
  assert.strictEqual(res.scheme, def.scheme, id + ": scheme");
  assert.strictEqual(attrs["data-color-theme"], id, id + ": data-color-theme");
  assert.strictEqual(attrs["data-theme"], def.scheme, id + ": data-theme");
  assert.strictEqual(documentElement.classList.contains("theme-light"), def.scheme === "light");
  assert.strictEqual(bodyEl.classList.contains("theme-light"), def.scheme === "light");
  assert.strictEqual(bodyEl.classList.contains("light"), def.scheme === "light");
  assert.strictEqual(store["wolfeden_color_theme"], id, id + ": persisted");
  assert.strictEqual(metaContent, def.metaColor, id + ": meta theme-color");
  assert.strictEqual(api.getActiveColorTheme(), id, id + ": getActiveColorTheme");
}
/* customs never clobber the classic base-scheme keys */
assert.strictEqual(store["wolfeden_theme"], undefined, "wolfeden_theme must survive customs");
assert.strictEqual(store["wolfeden_about_theme"], undefined, "legacy base key must survive customs");

/* --- browser path: window._applyWolfeDenTheme delegates, base persists ----- */
const calls = [];
globalThis.window._applyWolfeDenTheme = function (scheme, persist) {
  calls.push([scheme, persist]);
  attrs["data-theme"] = scheme;
  documentElement.classList.toggle("theme-light", scheme === "light");
  if (persist) store["wolfeden_theme"] = scheme;
};
api.applyColorTheme("default", { scheme: "light" });
assert.deepStrictEqual(calls[calls.length - 1], ["light", true]);
assert.strictEqual(attrs["data-theme"], "light");
assert.strictEqual(attrs["data-color-theme"], "default");
assert.strictEqual(store["wolfeden_theme"], "light");
api.applyColorTheme("hacker");
assert.deepStrictEqual(calls[calls.length - 1], ["dark", false]);
assert.strictEqual(store["wolfeden_theme"], "light", "custom must not overwrite the base key");

/* boot() re-applies the saved custom over an inline-controller clobber */
attrs["data-theme"] = "light";
api.boot();
assert.strictEqual(attrs["data-color-theme"], "hacker");
assert.strictEqual(attrs["data-theme"], "dark");

/* --- report tokens: non-null for all 6 with both card schemes, null default */
api.applyColorTheme("default");
assert.strictEqual(api.getReportThemeTokens("dark"), null);
assert.strictEqual(api.getReportThemeTokens("light"), null);
const tokenKeys = ["bg", "surface", "surface2", "border", "borderStrong", "text",
  "muted", "dim", "accent", "ok", "warn", "danger", "colorScheme"];
for (const id of CUSTOMS) {
  api.applyColorTheme(id);
  for (const base of ["light", "dark"]) {
    const t = api.getReportThemeTokens(base);
    assert.ok(t, id + ": tokens missing for base " + base);
    for (const k of tokenKeys) {
      assert.ok(t[k] !== undefined && t[k] !== null, id + ": token " + k + " missing");
    }
    assert.strictEqual(t.colorScheme, api.THEMES[id].scheme);
    assert.strictEqual(t.bg, api.THEMES[id].tokens.bg);
    assert.strictEqual(t.surface2, api.THEMES[id].tokens.surface2);
    assert.strictEqual(t.accent, api.THEMES[id].tokens.accent);
    assert.strictEqual(t.danger, api.THEMES[id].tokens.danger);
  }
  const t1 = api.getReportThemeTokens("dark");
  t1.bg = "#000000";
  assert.strictEqual(api.getReportThemeTokens("dark").bg, api.THEMES[id].tokens.bg,
    id + ": getReportThemeTokens must return a fresh copy");
}

/* --- WCAG 2.1 contrast floors for all 6 palettes --------------------------- */
function relLum(hex) {
  const m = /^#([0-9a-f]{6})$/i.exec(String(hex).trim());
  if (!m) throw new Error("bad hex: " + hex);
  const n = parseInt(m[1], 16);
  const chans = [(n >> 16) & 255, (n >> 8) & 255, n & 255].map(function (v) {
    const c = v / 255;
    return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
  });
  return 0.2126 * chans[0] + 0.7152 * chans[1] + 0.0722 * chans[2];
}
function contrast(a, b) {
  const l1 = relLum(a), l2 = relLum(b);
  const hi = Math.max(l1, l2), lo = Math.min(l1, l2);
  return (hi + 0.05) / (lo + 0.05);
}
for (const id of CUSTOMS) {
  const t = api.THEMES[id].tokens;
  const tb = contrast(t.text, t.bg);
  const ts = contrast(t.text, t.surface);
  const ab = contrast(t.accent, t.bg);
  const mb = contrast(t.muted, t.bg);
  assert.ok(tb >= 7.0, id + ": text/bg contrast " + tb.toFixed(2) + " < 7.0");
  assert.ok(ts >= 7.0, id + ": text/surface contrast " + ts.toFixed(2) + " < 7.0");
  assert.ok(ab >= 4.5, id + ": accent/bg contrast " + ab.toFixed(2) + " < 4.5");
  assert.ok(mb >= 4.5, id + ": muted/bg contrast " + mb.toFixed(2) + " < 4.5");
}

/* --- Green Home Day <-> Rainy Night smart flip ------------------------------ */
assert.strictEqual(api.resolveSmartToggleTarget("green-day"), "green-night");
assert.strictEqual(api.resolveSmartToggleTarget("green-night"), "green-day");
assert.strictEqual(api.resolveSmartToggleTarget("pink-room"), "default");
assert.strictEqual(api.resolveSmartToggleTarget("hacker"), "default");
assert.strictEqual(api.resolveSmartToggleTarget("default"), null);
api.applyColorTheme("green-day");
api.applyColorTheme(api.resolveSmartToggleTarget(api.getActiveColorTheme()));
assert.strictEqual(attrs["data-color-theme"], "green-night");
assert.strictEqual(attrs["data-theme"], "dark");
api.applyColorTheme(api.resolveSmartToggleTarget(api.getActiveColorTheme()));
assert.strictEqual(attrs["data-color-theme"], "green-day");
assert.strictEqual(attrs["data-theme"], "light");
/* any other custom returns to default with the base scheme toggled */
api.applyColorTheme("hacker");
assert.strictEqual(api.resolveSmartToggleTarget(api.getActiveColorTheme()), "default");
const hackerScheme = api.THEMES["hacker"].scheme;
api.applyColorTheme("default", { scheme: hackerScheme === "light" ? "dark" : "light" });
assert.strictEqual(attrs["data-color-theme"], "default");
assert.strictEqual(attrs["data-theme"], "light");

/* --- wallpaper opacity mode -------------------------------------------------- */
api.setBgOpacity("rich");
assert.strictEqual(attrs["data-theme-bg-opacity"], "rich");
assert.strictEqual(store["wolfeden_theme_bg_opacity"], "rich");
assert.strictEqual(api.getActiveBgOpacity(), "rich");
api.setBgOpacity("nonsense");
assert.strictEqual(attrs["data-theme-bg-opacity"], "subtle");
assert.strictEqual(store["wolfeden_theme_bg_opacity"], "subtle");
assert.strictEqual(api.getActiveBgOpacity(), "subtle");
delete attrs["data-theme-bg-opacity"];
store["wolfeden_theme_bg_opacity"] = "off";
assert.strictEqual(api.getActiveBgOpacity(), "off", "localStorage fallback");

/* --- persist:false (cross-tab sync) does not rewrite storage ----------------- */
api.applyColorTheme("kanagawa", { persist: false });
assert.strictEqual(attrs["data-color-theme"], "kanagawa");
assert.strictEqual(store["wolfeden_color_theme"], "default", "persist:false must not rewrite");

/* --- headless picker init is idempotent + report sync fires ------------------ */
api.initThemePicker();
api.initThemePicker();
let synced = 0;
globalThis.window.syncHtmlReportCardThemes = function () { synced += 1; };
api.applyColorTheme("christmas");
assert.ok(synced >= 1, "syncHtmlReportCardThemes must be called on theme change");

console.log("OK");
"""


class TestThemesJsBehaviorNode(unittest.TestCase):
    """Run the behavioral harness against js/themes.js under Node.js."""

    def test_themes_js_behavior_under_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        self.assertTrue(JS_FILE.is_file(), f"missing {JS_FILE}")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            script = pathlib.Path(td) / "verify_custom_themes.js"
            script.write_text(_THEMES_NODE_HARNESS, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(script), str(JS_FILE), str(INDEX_HTML)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f"Node harness failed:\n{proc.stderr}")
            self.assertEqual(proc.stdout.strip(), "OK")


class TestMonolithFreezeGuards(unittest.TestCase):
    """index.html/server.py carry only the tiny hooks — zero theme CSS/JS blocks."""

    @classmethod
    def setUpClass(cls):
        cls.html = INDEX_HTML.read_text(encoding="utf-8")
        cls.server_src = SERVER_PY.read_text(encoding="utf-8")
        cls.css_src = CSS_FILE.read_text(encoding="utf-8")

    def test_index_html_links_css_and_js_and_delegates_report_tokens(self):
        self.assertIn('<link rel="stylesheet" href="/css/themes.css">', self.html)
        self.assertIn('<script src="/js/themes.js"></script>', self.html)
        self.assertIn("WolfeDenThemes.getReportThemeTokens", self.html)
        self.assertIn("window.syncHtmlReportCardThemes = syncHtmlReportCardThemes;", self.html)
        # Pre-paint boot restores the saved custom theme + veil opacity.
        self.assertIn('localStorage.getItem("wolfeden_color_theme")', self.html)
        self.assertIn('localStorage.getItem("wolfeden_theme_bg_opacity")', self.html)

    def test_index_html_embeds_no_theme_css_or_picker_js_blocks(self):
        forbidden = (
            "--theme-bg-image",           # wallpaper layer lives in themes.css
            ":root[data-color-theme",    # palette selectors live in themes.css
            "wd-theme-popover",          # picker markup lives in themes.js
            "sidebarColorThemeBtn",
            "settingsColorThemeRow",
            "data-theme-bg-opacity=\"rich\"",
        )
        for marker in forbidden:
            with self.subTest(marker=marker):
                self.assertNotIn(marker, self.html)

    def test_css_carries_all_six_palette_selectors_and_wallpaper_layer(self):
        for theme_id in ("green-day", "green-night", "pink-room", "hacker", "christmas", "kanagawa"):
            with self.subTest(theme=theme_id):
                self.assertIn(f':root[data-theme][data-color-theme="{theme_id}"]', self.css_src)
        self.assertIn("main.main::before", self.css_src)
        self.assertIn("var(--theme-bg-image", self.css_src)
        for mode in ("off", "subtle", "rich"):
            self.assertIn(f'html[data-theme-bg-opacity="{mode}"]', self.css_src)

    def test_server_py_carries_the_single_css_dir_constant(self):
        self.assertIn('CSS_DIR = HERE / "css"', self.server_src)


if __name__ == "__main__":
    unittest.main()