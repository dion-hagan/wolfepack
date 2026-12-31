"""Unit and Playwright E2E tests for dynamic plugin themes (wp-3qi.8 Slice 2).

Covers:
1. Node.js unit tests of ``packages/wolfeden/js/themes.js``:
   - ``registerPluginThemes`` registers ``wolfepack-dev`` & ``wolfepack-dev-light``,
     generates safe ``:root[data-theme][data-color-theme="..."]`` CSS with derived
     ``--zone-*`` and ``--theme-bg-image: none``, and stays duplicate-free on
     repeat calls.
   - Defense-in-depth sanitizer rejects CSS-injection payloads (``url(...)``,
     ``</style><script>``, ``;``, invalid swatches, unknown-only vars, built-in
     ID collisions, and prototype-pollution keys) and strips unknown vars.
   - ``resolveSmartToggleTarget`` flips paired plugin themes dynamically and
     falls back to ``"default"`` for unpaired plugin themes.
   - ``getReportThemeTokens()`` returns exact fresh token copies for both
     ``wolfepack-dev`` and ``wolfepack-dev-light`` and triggers report sync.
   - ``localStorage`` reload hydration: ``boot()`` preserves an unknown saved
     plugin ID and ``registerPluginThemes()`` hydrates it automatically.
   - ``loadPluginThemes(fetchImpl)`` handles success, non-OK, and errors safely.
2. Hermetic Playwright E2E against an in-process ``WolfeDenServer`` on ``:0``
   intercepting ``**/api/plugins/themes`` on Desktop (1440x900) and iPhone
   (390x844):
   - Theme Picker popover & Settings grid render WolfePack.dev with the
     ``.wd-theme-plugin-badge`` ("Plugin") badge and searchable keywords.
   - Selecting ``wolfepack-dev`` sets ``data-color-theme="wolfepack-dev"``,
     ``data-theme="dark"``, computed ``--bg == #0b0a09``, ``--accent == #e8863e``.
   - Clicking the Dark/Light toggle flips to ``wolfepack-dev-light``
     (``data-theme="light"``, ``--bg == #f8f5ef``, ``--accent == #bf4f12``), and
     a full page reload preserves it.
   - ``WolfeDenThemes.getReportThemeTokens()`` returns exact plugin tokens.
   - Mobile popover & pair sub-buttons satisfy ``>= 44px`` touch targets.
"""
from __future__ import annotations

import json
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
JS_FILE = WOLFEDEN_DIR / "js" / "themes.js"
CSS_FILE = WOLFEDEN_DIR / "css" / "themes.css"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import server as _server  # noqa: E402

PLUGIN_THEMES_PAYLOAD = {
    "ok": True,
    "schema": "wolfeden-plugin-themes.v1",
    "themes": [
        {
            "id": "wolfepack-dev",
            "pluginId": "local.wolfepack-dev-theme",
            "pluginName": "WolfePack.dev Theme",
            "pluginVersion": "1.0.0",
            "source": "bundled",
            "label": "WolfePack.dev · Obsidian & Ember",
            "blurb": "Strong obsidian black & ember orange from wolfepack.dev",
            "scheme": "dark",
            "pairId": "wolfepack-dev-light",
            "metaColor": "#0b0a09",
            "swatch": "linear-gradient(135deg, #0b0a09 0%, #191613 52%, #e8863e 100%)",
            "tokens": {
                "bg": "#0b0a09",
                "sidebar": "#100e0c",
                "surface": "#191613",
                "surface2": "#1c1814",
                "elevated": "#1c1814",
                "hover": "#241f1a",
                "border": "rgba(245, 239, 230, 0.10)",
                "borderStrong": "rgba(245, 239, 230, 0.20)",
                "text": "#f4eee5",
                "muted": "#8c8276",
                "dim": "#5e564d",
                "accent": "#e8863e",
                "claude": "#e8863e",
                "accent2": "#f59e0b",
                "ok": "#58c285",
                "warn": "#f59e0b",
                "danger": "#eb7368",
            },
            "cssVars": {
                "--bg": "#0b0a09",
                "--sidebar": "#100e0c",
                "--surface": "#191613",
                "--surface-2": "#1c1814",
                "--elevated": "#1c1814",
                "--hover": "#241f1a",
                "--border": "rgba(245, 239, 230, 0.10)",
                "--border-strong": "rgba(245, 239, 230, 0.20)",
                "--text": "#f4eee5",
                "--muted": "#8c8276",
                "--dim": "#5e564d",
                "--accent": "#e8863e",
                "--claude": "#e8863e",
                "--accent-2": "#f59e0b",
                "--ok": "#58c285",
                "--warn": "#f59e0b",
                "--danger": "#eb7368",
                "--radius-sm": "6px",
                "--radius-md": "8px",
                "--theme-card-radius": "7px",
            },
        },
        {
            "id": "wolfepack-dev-light",
            "pluginId": "local.wolfepack-dev-theme",
            "pluginName": "WolfePack.dev Theme",
            "pluginVersion": "1.0.0",
            "source": "bundled",
            "label": "WolfePack.dev · Warm Paper & Ember",
            "blurb": "Warm paper light counterpart with burnt ember accent",
            "scheme": "light",
            "pairId": "wolfepack-dev",
            "metaColor": "#f8f5ef",
            "swatch": "linear-gradient(135deg, #f8f5ef 0%, #ede6da 52%, #bf4f12 100%)",
            "tokens": {
                "bg": "#f8f5ef",
                "sidebar": "#f1ece3",
                "surface": "#ede6da",
                "surface2": "#ffffff",
                "elevated": "#ffffff",
                "hover": "#e4dac9",
                "border": "rgba(28, 22, 16, 0.12)",
                "borderStrong": "rgba(28, 22, 16, 0.24)",
                "text": "#1f1913",
                "muted": "#5a4f44",
                "dim": "#786b5e",
                "accent": "#bf4f12",
                "claude": "#bf4f12",
                "accent2": "#d97706",
                "ok": "#1e6e42",
                "warn": "#9a5a0a",
                "danger": "#b83227",
            },
            "cssVars": {
                "--bg": "#f8f5ef",
                "--sidebar": "#f1ece3",
                "--surface": "#ede6da",
                "--surface-2": "#ffffff",
                "--elevated": "#ffffff",
                "--hover": "#e4dac9",
                "--border": "rgba(28, 22, 16, 0.12)",
                "--border-strong": "rgba(28, 22, 16, 0.24)",
                "--text": "#1f1913",
                "--muted": "#5a4f44",
                "--dim": "#786b5e",
                "--accent": "#bf4f12",
                "--claude": "#bf4f12",
                "--accent-2": "#d97706",
                "--ok": "#1e6e42",
                "--warn": "#9a5a0a",
                "--danger": "#b83227",
                "--radius-sm": "6px",
                "--radius-md": "8px",
                "--theme-card-radius": "7px",
            },
        },
    ],
    "errors": [],
}


_PLUGIN_NODE_HARNESS = r"""
const assert = require("assert");
const JS_PATH = process.argv[2];
const PAYLOAD = JSON.parse(process.argv[3]);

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
const store = Object.create(null);
const styleNodes = Object.create(null);
let metaContent = null;

const documentElement = {
  getAttribute: function (n) {
    return Object.prototype.hasOwnProperty.call(attrs, n) ? attrs[n] : null;
  },
  setAttribute: function (n, v) { attrs[n] = String(v); },
  classList: makeClassList(),
};
const bodyEl = { classList: makeClassList() };
const headEl = {
  appendChild: function (node) {
    if (node && node.id) styleNodes[node.id] = node;
    return node;
  },
};

globalThis.localStorage = {
  getItem: function (k) {
    return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null;
  },
  setItem: function (k, v) { store[k] = String(v); },
  removeItem: function (k) { delete store[k]; },
};
globalThis.document = {
  readyState: "loading",
  documentElement: documentElement,
  body: bodyEl,
  head: headEl,
  createElement: function (tag) {
    return {
      tagName: String(tag).toUpperCase(),
      id: "",
      textContent: "",
      parentNode: headEl,
      removeChild: function (child) {
        if (child && child.id) delete styleNodes[child.id];
      },
    };
  },
  addEventListener: function () {},
  removeEventListener: function () {},
  querySelector: function (sel) {
    if (sel && String(sel).indexOf("theme-color") !== -1) {
      return { setAttribute: function (n, v) { if (n === "content") metaContent = v; } };
    }
    return null;
  },
  querySelectorAll: function () { return []; },
  getElementById: function (id) {
    return Object.prototype.hasOwnProperty.call(styleNodes, id) ? styleNodes[id] : null;
  },
};
globalThis.window = { addEventListener: function () {}, innerWidth: 1280 };

const api = require(JS_PATH);

/* --- 1. boot() keeps unknown saved plugin theme ID intact in localStorage --- */
store["wolfeden_color_theme"] = "wolfepack-dev";
api.boot();
assert.strictEqual(store["wolfeden_color_theme"], "wolfepack-dev",
  "boot() must not overwrite saved plugin theme ID before plugin discovery");
assert.strictEqual(api.getActiveColorTheme(), "default");

/* --- 2. registerPluginThemes hydrates saved plugin theme & injects CSS ---- */
const res1 = api.registerPluginThemes(PAYLOAD);
assert.deepStrictEqual(res1.registered, ["wolfepack-dev", "wolfepack-dev-light"]);
assert.strictEqual(res1.rejected.length, 0);
assert.strictEqual(attrs["data-color-theme"], "wolfepack-dev",
  "registerPluginThemes must hydrate saved wolfepack-dev");
assert.strictEqual(attrs["data-theme"], "dark");
assert.strictEqual(metaContent, "#0b0a09");
assert.strictEqual(api.THEMES["wolfepack-dev"].isPlugin, true);
assert.strictEqual(api.THEMES["wolfepack-dev"].pairId, "wolfepack-dev-light");

const styleEl = styleNodes["wolfeden-plugin-themes"];
assert.ok(styleEl, "must inject <style id='wolfeden-plugin-themes'>");
assert.ok(styleEl.textContent.includes(':root[data-theme][data-color-theme="wolfepack-dev"]'));
assert.ok(styleEl.textContent.includes(':root[data-theme][data-color-theme="wolfepack-dev-light"]'));
assert.ok(styleEl.textContent.includes("--bg: #0b0a09;"));
assert.ok(styleEl.textContent.includes("--accent: #e8863e;"));
assert.ok(styleEl.textContent.includes("--bg: #f8f5ef;"));
assert.ok(styleEl.textContent.includes("--accent: #bf4f12;"));
assert.ok(styleEl.textContent.includes("--zone-rail:"));
assert.ok(styleEl.textContent.includes("--zone-controls: var(--surface);"));
assert.ok(styleEl.textContent.includes("--zone-list: var(--sidebar);"));
assert.ok(styleEl.textContent.includes("--zone-canvas: var(--bg);"));
assert.ok(styleEl.textContent.includes("--theme-bg-image: none;"));

/* --- 3. repeat registration produces zero duplicates ----------------------- */
const orderBefore = api.THEME_ORDER.slice();
const popBefore = api.POPOVER_ORDER.slice();
api.registerPluginThemes(PAYLOAD);
assert.deepStrictEqual(api.THEME_ORDER, orderBefore);
assert.deepStrictEqual(api.POPOVER_ORDER, popBefore);
assert.strictEqual(api.POPOVER_ORDER.filter(id => id === "wolfepack-dev").length, 1);
assert.strictEqual(api.POPOVER_ORDER.filter(id => id === "wolfepack-dev-light").length, 0,
  "paired plugin secondary belongs in inline sub-toggle, not duplicate row");

/* --- 4. smart dark/light toggle pairing & unpaired fallback ---------------- */
assert.strictEqual(api.resolveSmartToggleTarget("wolfepack-dev"), "wolfepack-dev-light");
assert.strictEqual(api.resolveSmartToggleTarget("wolfepack-dev-light"), "wolfepack-dev");
assert.strictEqual(api.resolveSmartToggleTarget("green-day"), "green-night");
assert.strictEqual(api.resolveSmartToggleTarget("green-night"), "green-day");

const soloRes = api.registerPluginThemes([
  {
    id: "solo-ember",
    scheme: "dark",
    label: "Solo Ember",
    cssVars: { "--bg": "#11100f", "--text": "#f5f0e8", "--accent": "#e8863e", "--unknown-var": "#123456" },
  },
]);
assert.deepStrictEqual(soloRes.registered, ["solo-ember"]);
assert.strictEqual(api.resolveSmartToggleTarget("solo-ember"), "default");
assert.strictEqual(api.THEMES["solo-ember"].cssVars["--unknown-var"], undefined,
  "unknown cssVars must be stripped");
assert.ok(!styleNodes["wolfeden-plugin-themes"].textContent.includes("--unknown-var"));

/* --- 5. report-card token propagation -------------------------------------- */
let syncCount = 0;
globalThis.window.syncHtmlReportCardThemes = function () { syncCount += 1; };
api.applyColorTheme("wolfepack-dev");
assert.ok(syncCount >= 1);
const darkTok = api.getReportThemeTokens("dark");
assert.strictEqual(darkTok.bg, "#0b0a09");
assert.strictEqual(darkTok.accent, "#e8863e");
assert.strictEqual(darkTok.colorScheme, "dark");
darkTok.bg = "#ffffff";
assert.strictEqual(api.getReportThemeTokens("dark").bg, "#0b0a09", "must return fresh copy");

api.applyColorTheme("wolfepack-dev-light");
const lightTok = api.getReportThemeTokens("light");
assert.strictEqual(lightTok.bg, "#f8f5ef");
assert.strictEqual(lightTok.accent, "#bf4f12");
assert.strictEqual(lightTok.colorScheme, "light");

/* --- 6. sanitizer rejects injections & built-in collisions ----------------- */
const badPayloads = [
  { id: "green-day", scheme: "dark", label: "Override", cssVars: { "--bg": "#000000", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "hacker", scheme: "dark", label: "Override", cssVars: { "--bg": "#000000", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "default", scheme: "dark", label: "Override", cssVars: { "--bg": "#000000", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "constructor", scheme: "dark", label: "Proto", cssVars: { "--bg": "#000000", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "__proto__", scheme: "dark", label: "Proto", cssVars: { "--bg": "#000000", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "evil-url", scheme: "dark", label: "Evil URL", cssVars: { "--bg": "url(https://evil.test/x.png)", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "evil-style", scheme: "dark", label: "Evil Tag", cssVars: { "--bg": "#000</style><script>alert(1)</script>", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "evil-semi", scheme: "dark", label: "Evil Semi", cssVars: { "--bg": "#000000; position: fixed", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "evil-unknown", scheme: "dark", label: "Unknown Only", cssVars: { "--evil-var": "red" } },
  { id: "evil-swatch", scheme: "dark", label: "Evil Swatch", swatch: "url(javascript:alert(1))", cssVars: { "--bg": "#000000", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "evil-expr", scheme: "dark", label: "Evil Expr", cssVars: { "--bg": "expression(alert(1))", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "evil-comment", scheme: "dark", label: "Evil Comment", cssVars: { "--bg": "#000000 /* x */", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "evil-upper", scheme: "dark", label: "Bad ID", cssVars: { "--bg": "#000000", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "BAD_ID", scheme: "dark", label: "Bad ID", cssVars: { "--bg": "#000000", "--text": "#ffffff", "--accent": "#ff0000" } },
  { id: "bad-scheme", scheme: "sepia", label: "Bad Scheme", cssVars: { "--bg": "#000000", "--text": "#ffffff", "--accent": "#ff0000" } },
];
// Remove the benign id entry before asserting all reject.
badPayloads.splice(12, 1);
for (const bad of badPayloads) {
  assert.strictEqual(api.sanitizePluginTheme(bad), null, "should reject " + JSON.stringify(bad.id));
}
assert.strictEqual(api.THEMES["green-day"].isPlugin, undefined, "built-in green-day must remain untouched");
assert.strictEqual(api.THEMES["hacker"].isPlugin, undefined, "built-in hacker must remain untouched");

/* --- 7. loadPluginThemes handles success, 500, and rejection --------------- */
(async function () {
  const okRes = await api.loadPluginThemes(async function (url) {
    assert.strictEqual(url, "/api/plugins/themes");
    return { ok: true, json: async function () { return PAYLOAD; } };
  });
  assert.strictEqual(okRes.ok, true);
  assert.deepStrictEqual(okRes.registered, ["wolfepack-dev", "wolfepack-dev-light"]);
  assert.strictEqual(api.getPluginThemes().length, 2, "replace:true drops old solo-ember");

  const failRes = await api.loadPluginThemes(async function () {
    return { ok: false, json: async function () { return {}; } };
  });
  assert.strictEqual(failRes.ok, false);

  const errRes = await api.loadPluginThemes(async function () {
    throw new Error("offline");
  });
  assert.strictEqual(errRes.ok, false);

  console.log("OK");
})().catch(function (err) {
  console.error(err);
  process.exit(1);
});
"""


class TestPluginThemesNodeUnit(unittest.TestCase):
    """Node.js unit checks for dynamic plugin theme support in js/themes.js."""

    def test_plugin_themes_sanitizer_pairing_hydration_and_loader(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not available")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            script = pathlib.Path(td) / "verify_plugin_themes.js"
            script.write_text(_PLUGIN_NODE_HARNESS, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(script), str(JS_FILE), json.dumps(PLUGIN_THEMES_PAYLOAD)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, f"Node harness failed:\n{proc.stdout}\n{proc.stderr}")
            self.assertEqual(proc.stdout.strip(), "OK")


class TestPluginThemesPlaywrightE2E(unittest.TestCase):
    """Hermetic Playwright E2E verifying Desktop & iPhone plugin theme UX."""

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

    def _run_e2e(self, viewport: dict[str, int], mobile: bool = False):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright is not installed")

        base_url = f"http://127.0.0.1:{self.httpd.server_address[1]}/"
        with sync_playwright() as playwright:
            if not pathlib.Path(playwright.chromium.executable_path).is_file():
                self.skipTest("Playwright Chromium is not installed")
            browser = playwright.chromium.launch(headless=True)
            try:
                context = browser.new_context(viewport=viewport, is_mobile=mobile, has_touch=mobile)
                page = context.new_page()
                page_errors: list[str] = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                def handle_plugin_themes(route):
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(PLUGIN_THEMES_PAYLOAD),
                    )

                def handle_onboarding(route):
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "ok": True,
                            "install_profile": "existing_complete",
                            "state": "celebration_complete",
                            "dismissed": True,
                        }),
                    )

                page.route("**/api/plugins/themes", handle_plugin_themes)
                page.route("**/api/onboarding", handle_onboarding)
                page.goto(base_url, wait_until="domcontentloaded")
                page.wait_for_function(
                    "() => window.WolfeDenThemes && WolfeDenThemes.getPluginThemes().length === 2"
                )

                # Popover & Settings grid both render WolfePack.dev with the Plugin badge.
                pop_row = page.locator('#colorThemePopover [data-wd-theme-row="wolfepack-dev"]')
                self.assertEqual(pop_row.count(), 1)
                self.assertIn("WolfePack.dev", pop_row.text_content() or "")
                self.assertEqual(pop_row.locator(".wd-theme-plugin-badge").text_content(), "Plugin")

                settings_card = page.locator('#settingsColorThemeRow [data-wd-theme-card="wolfepack-dev"]')
                self.assertEqual(settings_card.count(), 1)
                self.assertIn("WolfePack.dev", settings_card.text_content() or "")
                self.assertEqual(settings_card.locator(".wd-theme-plugin-badge").text_content(), "Plugin")
                keywords = page.locator("#settingsColorThemeRow").get_attribute("data-keywords") or ""
                for kw in ("wolfepack", "obsidian", "ember", "plugin"):
                    self.assertIn(kw, keywords)

                # Open popover (and check mobile layout + >=44px touch targets on iPhone).
                if mobile:
                    page.evaluate("() => { const b = document.getElementById('sidebarColorThemeBtn'); if (b) b.scrollIntoView(); }")
                page.evaluate("() => document.getElementById('sidebarColorThemeBtn').click()")
                pop = page.locator("#colorThemePopover")
                self.assertTrue(pop.evaluate("el => el.classList.contains('open')"))
                if mobile:
                    self.assertTrue(pop.evaluate("el => el.classList.contains('wd-pop-mobile')"))
                    row_h = pop_row.evaluate("el => el.getBoundingClientRect().height")
                    self.assertGreaterEqual(row_h, 44.0)
                    sub_h = pop.locator('[data-wd-plugin-sub="wolfepack-dev-light"]').evaluate(
                        "el => el.getBoundingClientRect().height"
                    )
                    self.assertGreaterEqual(sub_h, 44.0)

                # Select wolfepack-dev and verify live computed CSS tokens + report tokens.
                pop_row.click()
                self.assertEqual(page.evaluate("() => document.documentElement.getAttribute('data-color-theme')"), "wolfepack-dev")
                self.assertEqual(page.evaluate("() => document.documentElement.getAttribute('data-theme')"), "dark")
                computed_dark = page.evaluate("""() => {
                    const cs = getComputedStyle(document.documentElement);
                    return {
                        bg: cs.getPropertyValue('--bg').trim().toLowerCase(),
                        accent: cs.getPropertyValue('--accent').trim().toLowerCase(),
                    };
                }""")
                self.assertEqual(computed_dark, {"bg": "#0b0a09", "accent": "#e8863e"})

                report_dark = page.evaluate("() => WolfeDenThemes.getReportThemeTokens()")
                self.assertEqual(report_dark["bg"], "#0b0a09")
                self.assertEqual(report_dark["accent"], "#e8863e")
                self.assertEqual(report_dark["colorScheme"], "dark")

                # Click the Dark/Light toggle -> flips directly to wolfepack-dev-light!
                page.evaluate("() => document.querySelector('[data-wolfeden-theme-toggle]').click()")
                self.assertEqual(page.evaluate("() => document.documentElement.getAttribute('data-color-theme')"), "wolfepack-dev-light")
                self.assertEqual(page.evaluate("() => document.documentElement.getAttribute('data-theme')"), "light")
                computed_light = page.evaluate("""() => {
                    const cs = getComputedStyle(document.documentElement);
                    return {
                        bg: cs.getPropertyValue('--bg').trim().toLowerCase(),
                        accent: cs.getPropertyValue('--accent').trim().toLowerCase(),
                    };
                }""")
                self.assertEqual(computed_light, {"bg": "#f8f5ef", "accent": "#bf4f12"})

                report_light = page.evaluate("() => WolfeDenThemes.getReportThemeTokens()")
                self.assertEqual(report_light["bg"], "#f8f5ef")
                self.assertEqual(report_light["accent"], "#bf4f12")
                self.assertEqual(report_light["colorScheme"], "light")

                # Full reload preserves wolfepack-dev-light after async /api/plugins/themes hydration.
                page.reload(wait_until="domcontentloaded")
                page.wait_for_function(
                    "() => window.WolfeDenThemes && WolfeDenThemes.getPluginThemes().length === 2"
                )
                self.assertEqual(page.evaluate("() => document.documentElement.getAttribute('data-color-theme')"), "wolfepack-dev-light")
                self.assertEqual(page.evaluate("() => document.documentElement.getAttribute('data-theme')"), "light")
                self.assertEqual(
                    page.evaluate("() => getComputedStyle(document.documentElement).getPropertyValue('--bg').trim().toLowerCase()"),
                    "#f8f5ef",
                )
                self.assertEqual(page_errors, [], f"unexpected page errors: {page_errors}")
            finally:
                browser.close()

    def test_desktop_1440x900_plugin_themes_e2e(self):
        self._run_e2e({"width": 1440, "height": 900}, mobile=False)

    def test_iphone_390x844_plugin_themes_e2e(self):
        self._run_e2e({"width": 390, "height": 844}, mobile=True)


if __name__ == "__main__":
    unittest.main()
