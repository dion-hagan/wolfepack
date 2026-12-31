"""Verification suite for Bead wp-06a.101:
Promote WolfePack.dev theme to Core default & default fresh users to Light mode.

Covers:
1. Core default palette tokens match Warm Ivory & Ember (Light) and Obsidian & Ember
   (Dark) across wolfeden-tokens.css, index.html, mobile.html, about.html, guide.html,
   js/themes.js, and js/plugin-slots.js.
2. Fresh-user (empty localStorage) boot resolves to "light" across index.html,
   mobile.html, about.html, guide.html, js/themes.js, js/guide-app.js,
   js/mobile-companion-shell.js, and scripts/first-run-sandbox.py.
3. Explicit localStorage.wolfeden_theme = "dark" (or "light") is strictly preserved.
4. Auto-migration of wolfepack-dev -> "default" (dark if unset) and
   wolfepack-dev-light -> "default" (light if unset), preserving explicit base scheme.
5. Gate 3 graduation: zero duplicate wolfepack-dev / wolfepack-dev-light entry in
   live /api/plugins/themes discovery or WolfeDenThemes.registerPluginThemes().
"""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
REAL_PLUGINS = ROOT / "plugins"

for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests import _isolation  # noqa: E402

_isolation.install_test_sandbox()

import plugin_themes as pt  # noqa: E402

LIGHT_CORE = {
    "bg": "#f8f5ef",
    "sidebar": "#e8e1d4",
    "surface": "#fdfbf7",
    "surface2": "#f0ebe2",
    "elevated": "#fdfbf7",
    "hover": "#e6dfd2",
    "border": "rgba(24, 20, 16, 0.11)",
    "borderStrong": "rgba(24, 20, 16, 0.24)",
    "text": "#171310",
    "muted": "#675c51",
    "dim": "#988b7d",
    "accent": "#bf4f12",
    "claude": "#bf4f12",
    "accent2": "#b45309",
    "ok": "#177240",
    "warn": "#b45309",
    "danger": "#b42b23",
    "accentSoft": "rgba(191, 79, 18, 0.065)",
    "accentLine": "rgba(191, 79, 18, 0.45)",
    "metaColor": "#f8f5ef",
}

DARK_CORE = {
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
    "accentSoft": "rgba(232, 134, 62, 0.08)",
    "accentLine": "rgba(232, 134, 62, 0.48)",
    "metaColor": "#0b0a09",
}


def _extract_first_script(html: str) -> str:
    m = re.search(r"<script>([\s\S]*?)</script>", html)
    if not m:
        raise AssertionError("No inline boot <script> found")
    return m.group(1)


def _run_node(script: str, *args: str) -> str:
    proc = subprocess.run(
        ["node", "-e", script, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(f"Node check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
    return proc.stdout.strip()


class TestCoreDefaultPaletteTokens(unittest.TestCase):
    def test_wolfeden_tokens_css_has_warm_ivory_and_obsidian(self) -> None:
        css = (WOLFEDEN_DIR / "css" / "wolfeden-tokens.css").read_text(encoding="utf-8")
        for needle in (
            "--bg: #f8f5ef;",
            "--sidebar: #e8e1d4;",
            "--surface: #fdfbf7;",
            "--surface-2: #f0ebe2;",
            "--text: #171310;",
            "--accent: #bf4f12;",
            "--ok: #177240;",
            "--warn: #b45309;",
            "--danger: #b42b23;",
            "--accent-soft: rgba(191, 79, 18, 0.065);",
            "--accent-line: rgba(191, 79, 18, 0.45);",
            "--bg: #0b0a09;",
            "--sidebar: #100e0c;",
            "--surface: #191613;",
            "--surface-2: #1c1814;",
            "--text: #f4eee5;",
            "--accent: #e8863e;",
            "--ok: #58c285;",
            "--warn: #f59e0b;",
            "--danger: #eb7368;",
            "--accent-soft: rgba(232, 134, 62, 0.08);",
            "--accent-line: rgba(232, 134, 62, 0.48);",
        ):
            with self.subTest(needle=needle):
                self.assertIn(needle, css)

    def test_html_surfaces_use_core_default_palette_and_theme_color(self) -> None:
        for name in ("about.html", "guide.html"):
            html = (WOLFEDEN_DIR / name).read_text(encoding="utf-8")
            with self.subTest(file=name):
                self.assertIn('<meta name="theme-color" content="#f8f5ef">', html)
                self.assertIn('data-theme="light"', html.splitlines()[1])
                self.assertIn("--bg: #f8f5ef;", html)
                self.assertIn("--text: #171310;", html)
                self.assertIn("--bg: #0b0a09;", html)
                self.assertIn("--text: #f4eee5;", html)
        mobile_html = (WOLFEDEN_DIR / "mobile.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="theme-color" content="#f8f5ef">', mobile_html)
        self.assertIn('data-theme="light"', mobile_html.splitlines()[1])
        self.assertIn('href="/css/wolfeden-tokens.css"', mobile_html)

        index_html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn('<meta name="theme-color" content="#f8f5ef">', index_html)
        self.assertIn('data-theme="light"', index_html.splitlines()[1])
        self.assertLess(
            index_html.index('href="/css/wolfeden-tokens.css"'),
            index_html.index("<style>"),
            "wolfeden-tokens.css must load before inline <style>",
        )
        self.assertIn('bg: "#f8f5ef"', index_html)
        self.assertIn('text: "#171310"', index_html)
        self.assertIn('accent: "#bf4f12"', index_html)
        self.assertIn('bg: "#0b0a09"', index_html)
        self.assertIn('text: "#f4eee5"', index_html)
        self.assertIn('accent: "#e8863e"', index_html)

    def test_themes_js_default_entry_matches_exact_palette(self) -> None:
        node_script = r"""
const assert = require("assert");
const api = require(process.argv[1]);
const expectedLight = JSON.parse(process.argv[2]);
const expectedDark = JSON.parse(process.argv[3]);
const def = api.THEMES.default;
assert.strictEqual(def.metaColor, "#f8f5ef");
assert.strictEqual(def.swatch, "linear-gradient(135deg, #f8f5ef 0%, #fdfbf7 52%, #bf4f12 100%)");
for (const [k, v] of Object.entries(expectedLight)) {
  assert.strictEqual(def.tokens.light[k], v, "light." + k);
}
for (const [k, v] of Object.entries(expectedDark)) {
  assert.strictEqual(def.tokens.dark[k], v, "dark." + k);
}
console.log("OK");
"""
        out = _run_node(
            node_script,
            str(WOLFEDEN_DIR / "js" / "themes.js"),
            json.dumps(LIGHT_CORE),
            json.dumps(DARK_CORE),
        )
        self.assertEqual(out, "OK")


class TestFreshUserLightDefaultAndPreservation(unittest.TestCase):
    def _run_boot_script(self, html_name: str, initial_store: dict[str, str]) -> dict[str, object]:
        html = (WOLFEDEN_DIR / html_name).read_text(encoding="utf-8")
        boot = _extract_first_script(html)
        runner = r"""
const store = Object.assign(Object.create(null), JSON.parse(process.argv[2]));
const attrs = Object.create(null);
const classes = new Set();
let metaContent = null;
globalThis.localStorage = {
  getItem: (k) => Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null,
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: (k) => { delete store[k]; },
};
globalThis.document = {
  documentElement: {
    getAttribute: (n) => Object.prototype.hasOwnProperty.call(attrs, n) ? attrs[n] : null,
    setAttribute: (n, v) => { attrs[n] = String(v); },
    removeAttribute: (n) => { delete attrs[n]; },
    classList: {
      add: (c) => classes.add(c),
      remove: (c) => classes.delete(c),
      toggle: (c, f) => { const on = f === undefined ? !classes.has(c) : !!f; if (on) classes.add(c); else classes.delete(c); return on; },
      contains: (c) => classes.has(c),
    },
  },
  querySelector: (sel) => String(sel).includes("theme-color")
    ? { setAttribute: (n, v) => { if (n === "content") metaContent = v; } }
    : null,
};
eval(process.argv[1]);
console.log(JSON.stringify({ theme: attrs["data-theme"], colorTheme: attrs["data-color-theme"] || null, meta: metaContent, store }));
"""
        return json.loads(_run_node(runner, boot, json.dumps(initial_store)))

    def test_all_html_boot_scripts_default_fresh_users_to_light(self) -> None:
        for name in ("index.html", "mobile.html", "about.html", "guide.html"):
            with self.subTest(file=name):
                res = self._run_boot_script(name, {})
                self.assertEqual(res["theme"], "light")
                self.assertEqual(res["meta"], "#f8f5ef")

    def test_all_html_boot_scripts_preserve_explicit_dark(self) -> None:
        for name in ("index.html", "mobile.html", "about.html", "guide.html"):
            with self.subTest(file=name):
                res = self._run_boot_script(name, {"wolfeden_theme": "dark"})
                self.assertEqual(res["theme"], "dark")
                self.assertEqual(res["meta"], "#0b0a09")

    def test_index_and_mobile_boot_scripts_migrate_graduated_themes(self) -> None:
        for name in ("index.html", "mobile.html"):
            with self.subTest(file=name, case="wolfepack-dev-unset"):
                res = self._run_boot_script(name, {"wolfeden_color_theme": "wolfepack-dev"})
                self.assertEqual(res["theme"], "dark")
                self.assertEqual(res["meta"], "#0b0a09")
                self.assertEqual(res["store"]["wolfeden_color_theme"], "default")
                self.assertEqual(res["store"]["wolfeden_theme"], "dark")
            with self.subTest(file=name, case="wolfepack-dev-light-unset"):
                res = self._run_boot_script(name, {"wolfeden_color_theme": "wolfepack-dev-light"})
                self.assertEqual(res["theme"], "light")
                self.assertEqual(res["meta"], "#f8f5ef")
                self.assertEqual(res["store"]["wolfeden_color_theme"], "default")
                self.assertEqual(res["store"]["wolfeden_theme"], "light")
            with self.subTest(file=name, case="wolfepack-dev-explicit-light-preserved"):
                res = self._run_boot_script(
                    name,
                    {"wolfeden_color_theme": "wolfepack-dev", "wolfeden_theme": "light"},
                )
                self.assertEqual(res["theme"], "light")
                self.assertEqual(res["store"]["wolfeden_color_theme"], "default")
                self.assertEqual(res["store"]["wolfeden_theme"], "light")

    def test_js_modules_default_to_light(self) -> None:
        guide_src = (WOLFEDEN_DIR / "js" / "guide-app.js").read_text(encoding="utf-8")
        self.assertIn('return "light";', guide_src)
        self.assertIn('isLight ? "#f8f5ef" : "#0b0a09"', guide_src)

        mobile_src = (WOLFEDEN_DIR / "js" / "mobile-companion-shell.js").read_text(encoding="utf-8")
        self.assertIn('document.documentElement.getAttribute("data-theme") || "light"', mobile_src)
        self.assertIn('next === "light" ? "#f8f5ef" : "#0b0a09"', mobile_src)

        slots_src = (WOLFEDEN_DIR / "js" / "plugin-slots.js").read_text(encoding="utf-8")
        self.assertIn('"--bg": "#f8f5ef"', slots_src)
        self.assertIn('"--accent": "#bf4f12"', slots_src)
        self.assertIn('"--bg": "#0b0a09"', slots_src)
        self.assertIn('"--accent": "#e8863e"', slots_src)
        self.assertIn('let theme = "light";', slots_src)

    def test_first_run_sandbox_inherits_fresh_light_default(self) -> None:
        sandbox_src = (ROOT / "scripts" / "first-run-sandbox.py").read_text(encoding="utf-8")
        self.assertNotIn("wolfeden_theme", sandbox_src.lower())
        self.assertNotIn("data-theme", sandbox_src.lower())


class TestMigrationAndGate3Graduation(unittest.TestCase):
    def test_themes_js_migration_and_no_duplicate_plugin_entry(self) -> None:
        node_script = r"""
const assert = require("assert");
const JS_PATH = process.argv[1];

function runWith(initialStore) {
  delete require.cache[require.resolve(JS_PATH)];
  const store = Object.assign(Object.create(null), initialStore);
  const attrs = Object.create(null);
  let metaContent = null;
  const classes = new Set();
  const classList = {
    add: (c) => classes.add(c),
    remove: (c) => classes.delete(c),
    toggle: (c, f) => { const on = f === undefined ? !classes.has(c) : !!f; if (on) classes.add(c); else classes.delete(c); return on; },
    contains: (c) => classes.has(c),
  };
  globalThis.localStorage = {
    getItem: (k) => Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null,
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  };
  globalThis.document = {
    readyState: "loading",
    documentElement: {
      getAttribute: (n) => Object.prototype.hasOwnProperty.call(attrs, n) ? attrs[n] : null,
      setAttribute: (n, v) => { attrs[n] = String(v); },
      classList,
    },
    body: { classList },
    head: { appendChild: (n) => n },
    createElement: () => ({ style: {}, setAttribute: () => {}, appendChild: () => {} }),
    addEventListener: () => {},
    querySelector: (sel) => String(sel).includes("theme-color")
      ? { setAttribute: (n, v) => { if (n === "content") metaContent = v; } }
      : null,
    querySelectorAll: () => [],
    getElementById: () => null,
  };
  globalThis.window = { addEventListener: () => {}, innerWidth: 1280 };
  const api = require(JS_PATH);
  api.boot();
  return { api, store, attrs, metaContent };
}

// Fresh user -> light
const fresh = runWith({});
assert.strictEqual(fresh.api.readSavedBaseScheme(), "light");
assert.strictEqual(fresh.attrs["data-theme"], "light");
assert.strictEqual(fresh.metaContent, "#f8f5ef");

// Explicit dark preserved
const explicitDark = runWith({ wolfeden_theme: "dark" });
assert.strictEqual(explicitDark.attrs["data-theme"], "dark");
assert.strictEqual(explicitDark.metaContent, "#0b0a09");

// wolfepack-dev -> default (dark if unset)
const migDark = runWith({ wolfeden_color_theme: "wolfepack-dev" });
assert.strictEqual(migDark.store.wolfeden_color_theme, "default");
assert.strictEqual(migDark.store.wolfeden_theme, "dark");
assert.strictEqual(migDark.attrs["data-color-theme"], "default");
assert.strictEqual(migDark.attrs["data-theme"], "dark");

// wolfepack-dev-light -> default (light if unset)
const migLight = runWith({ wolfeden_color_theme: "wolfepack-dev-light" });
assert.strictEqual(migLight.store.wolfeden_color_theme, "default");
assert.strictEqual(migLight.store.wolfeden_theme, "light");
assert.strictEqual(migLight.attrs["data-color-theme"], "default");
assert.strictEqual(migLight.attrs["data-theme"], "light");

// Explicit wolfeden_theme preserved across migration
const migPreserve = runWith({ wolfeden_color_theme: "wolfepack-dev", wolfeden_theme: "light" });
assert.strictEqual(migPreserve.store.wolfeden_color_theme, "default");
assert.strictEqual(migPreserve.store.wolfeden_theme, "light");
assert.strictEqual(migPreserve.attrs["data-theme"], "light");

// Graduated plugin IDs are rejected so picker never duplicates Core default
const dupRes = fresh.api.registerPluginThemes([
  { id: "wolfepack-dev", scheme: "dark", label: "WolfePack.dev", tokens: { bg: "#0b0a09", text: "#f4eee5", accent: "#e8863e" } },
  { id: "wolfepack-dev-light", scheme: "light", label: "WolfePack.dev Light", tokens: { bg: "#f8f5ef", text: "#171310", accent: "#bf4f12" } },
]);
assert.deepStrictEqual(dupRes.registered, []);
assert.strictEqual(dupRes.rejected.length, 2);
assert.strictEqual(fresh.api.getPluginThemes().length, 0);
console.log("OK");
"""
        self.assertEqual(_run_node(node_script, str(WOLFEDEN_DIR / "js" / "themes.js")), "OK")

    def test_discover_themes_omits_graduated_plugin_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as empty_user:
            live = pt.discover_themes(bundled_dir=REAL_PLUGINS, user_dir=pathlib.Path(empty_user))
            self.assertTrue(live["ok"])
            self.assertEqual(live["errors"], [])
            ids = {t["id"] for t in live["themes"]}
            self.assertNotIn("wolfepack-dev", ids)
            self.assertNotIn("wolfepack-dev-light", ids)
            self.assertIn("local.wolfepack-dev-theme", pt.GRADUATED_THEME_PLUGIN_IDS)


if __name__ == "__main__":
    unittest.main()
