"""wp-06a.44 — Spend banner Dismiss/Snooze & top-bar overlap tests.

Hermetic tests (no live server, no network, no home-dir mutation):
1. Static asset serving via ``routes_static.serve_js`` / ``serve_css``.
2. ``packages/wolfeden/index.html`` wiring (link/script tags, thin delegation
   in ``renderTopBanners()``, click handler for ``dismiss-banner`` only on
   ``el.spendBanners``, and ``#spendBanners`` inside ``<main class="main">``).
3. CSS layout, overlap prevention, responsive wrapping, and theme-safe tokens.
4. Runtime JS behavior (executed via Node in a temp dir): dismiss buttons on
   all 4 variants, overload ``Snooze 15m`` preserved, ``sessionStorage``
   persistence across simulated reloads, escalation re-show for severity/pack/
   threshold/trigger changes, escaping, and storage-error fallback.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import sys
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import routes_static as routes_static_mod  # noqa: E402

INDEX_HTML = WOLFEDEN_DIR / "index.html"
BANNER_JS = WOLFEDEN_DIR / "js" / "spend-banner-dismiss.js"
BANNER_CSS = WOLFEDEN_DIR / "css" / "spend-banner-dismiss.css"


class _StubHandler:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.json_resp: tuple[int, dict] | None = None

    def _send(self, code, body, ctype, cache_control=None, extra_headers=None):
        self.sent.append({
            "code": code,
            "body": body,
            "ctype": ctype,
            "cache_control": cache_control,
        })

    def _json(self, code, payload):
        self.json_resp = (code, payload)


class TestSpendBannerDismissAssets(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = types.SimpleNamespace(
            JS_DIR=WOLFEDEN_DIR / "js",
            CSS_DIR=WOLFEDEN_DIR / "css",
        )
        self.index_text = INDEX_HTML.read_text(encoding="utf-8")
        self.js_text = BANNER_JS.read_text(encoding="utf-8")
        self.css_text = BANNER_CSS.read_text(encoding="utf-8")

    def test_static_routes_serve_js_and_css(self) -> None:
        h_js = _StubHandler()
        routes_static_mod.serve_js(h_js, "spend-banner-dismiss.js", self.srv)
        self.assertEqual(len(h_js.sent), 1)
        self.assertEqual(h_js.sent[0]["code"], 200)
        self.assertIn("javascript", h_js.sent[0]["ctype"])
        self.assertIn(b"SpendBannerDismiss", h_js.sent[0]["body"])

        h_css = _StubHandler()
        routes_static_mod.serve_css(h_css, "spend-banner-dismiss.css", self.srv)
        self.assertEqual(len(h_css.sent), 1)
        self.assertEqual(h_css.sent[0]["code"], 200)
        self.assertIn("text/css", h_css.sent[0]["ctype"])
        self.assertIn(b"#spendBanners", h_css.sent[0]["body"])

        h_bad = _StubHandler()
        routes_static_mod.serve_js(h_bad, "../server.py", self.srv)
        self.assertIsNotNone(h_bad.json_resp)
        self.assertEqual(h_bad.json_resp[0], 404)

    def test_index_html_wires_assets_and_delegation(self) -> None:
        self.assertIn(
            '<link rel="stylesheet" href="/css/spend-banner-dismiss.css">',
            self.index_text,
        )
        self.assertIn(
            '<script src="/js/spend-banner-dismiss.js"></script>',
            self.index_text,
        )
        self.assertIn(
            'window.SpendBannerDismiss.buildBannersHtml(bm, sg, wg, state, esc)',
            self.index_text,
        )
        self.assertIn(
            'window.SpendBannerDismiss.handleDismissClick(btn)',
            self.index_text,
        )
        # Ensure dismiss-banner click handling is ONLY in el.spendBanners,
        # not accidentally duplicated in el.tasksOverloadBanner.
        self.assertEqual(
            self.index_text.count('else if (act === "dismiss-banner")'),
            1,
        )
        self.assertEqual(
            self.index_text.count('data-spend-act="dismiss-banner"'),
            0,
        )
        # Ensure #spendBanners sits in normal flow right inside <main class="main">.
        main_pos = self.index_text.index('<main class="main">')
        banners_pos = self.index_text.index('<div class="spend-banners" id="spendBanners"></div>')
        header_pos = self.index_text.index('id="threadHeader"', banners_pos)
        self.assertGreater(banners_pos, main_pos)
        self.assertLess(banners_pos, header_pos)

    def test_css_prevents_overlap_and_uses_theme_tokens(self) -> None:
        # Must NEVER be fixed/absolute.
        self.assertIsNone(re.search(r"position\s*:\s*(?:fixed|absolute)", self.css_text))
        self.assertIn("position: relative;", self.css_text)
        self.assertIn("flex-wrap: wrap;", self.css_text)
        self.assertIn("max-height:", self.css_text)
        self.assertIn("overflow-y: auto;", self.css_text)
        self.assertIn("#spendBanners.spend-banners:empty", self.css_text)
        self.assertIn(".app.sidebar-collapsed #spendBanners .spend-banner", self.css_text)
        self.assertIn("padding-left: 56px;", self.css_text)
        self.assertIn("@media (max-width: 820px)", self.css_text)
        self.assertIn("@media (max-width: 480px)", self.css_text)
        self.assertIn("padding-left: 52px;", self.css_text)
        # Theme-safe tokens instead of hardcoded light-only text colors.
        for tok in ("var(--warn)", "var(--danger)", "var(--text)", "var(--surface)", "var(--border)"):
            self.assertIn(tok, self.css_text)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,6}", self.css_text))


class TestSpendBannerDismissBehavior(unittest.TestCase):
    def test_node_dismiss_persistence_and_escalation(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")

        js_path = BANNER_JS.resolve().as_posix()
        harness = f"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const code = fs.readFileSync({json.dumps(js_path)}, 'utf8');

function makeStorage(shouldThrow) {{
  const data = Object.create(null);
  return {{
    getItem(k) {{
      if (shouldThrow) throw new Error('blocked');
      return Object.prototype.hasOwnProperty.call(data, k) ? data[k] : null;
    }},
    setItem(k, v) {{
      if (shouldThrow) throw new Error('blocked');
      data[k] = String(v);
    }},
    removeItem(k) {{
      if (shouldThrow) throw new Error('blocked');
      delete data[k];
    }},
    _dump() {{ return Object.assign({{}}, data); }}
  }};
}}

function loadModule(storage) {{
  const ctx = {{
    window: null,
    sessionStorage: storage,
    Date: Date,
    JSON: JSON,
    Object: Object,
    Array: Array,
    String: String,
    Number: Number,
    Boolean: Boolean
  }};
  ctx.window = ctx;
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(code, ctx, {{ filename: 'spend-banner-dismiss.js' }});
  return ctx.window.SpendBannerDismiss;
}}

const esc = (v) => String(v == null ? '' : v)
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

const storage = makeStorage(false);
let mod = loadModule(storage);

// 1. All 4 spend variants render Dismiss button with key + sig; overload keeps Snooze 15m.
const sgAll = {{
  active_pack: {{ id: 'codex', name: 'Codex' }},
  active_platform: 'codex',
  low_spend_scope: 'global',
  primary_peak_pct: 96,
  auto_triggered: false,
  recommended_failover_pack: {{ id: 'claude', name: 'Claude' }}
}};
const bmAll = {{
  copy: {{ activePlatform: 'codex' }},
  lowOn: true,
  maintOn: true,
  scope: 'global',
  failoverBanner: {{ title: 'Failover', body: 'Switch <script>' }},
  warnBanner: {{ title: '95% Warn', body: 'Almost full' }},
  lowSpendBanner: {{ title: 'Low-Spend', body: 'Active on Codex' }},
  maintBanner: {{ title: 'MAINTENANCE', body: 'Pause work' }}
}};
const wgOver = {{
  overloaded: true,
  level: 'warn',
  reasons: [{{ message: 'Too many WIP' }}]
}};
const htmlAll = mod.buildBannersHtml(bmAll, sgAll, wgOver, {{ overloadSnoozedUntil: 0 }}, esc);
for (const k of ['failover', 'warn95', 'lowspend', 'maint']) {{
  assert(htmlAll.includes('data-banner-key="' + k + '"'), 'missing banner key ' + k);
  const re = new RegExp('data-spend-act="dismiss-banner"[^>]*data-banner-key="' + k + '"[^>]*data-banner-sig="([^"]+)"');
  assert(re.test(htmlAll), 'missing dismiss button with sig for ' + k);
}}
assert(htmlAll.includes('data-spend-act="snooze-overload"'), 'overload Snooze 15m missing');
assert(htmlAll.includes('Snooze 15m'), 'overload label missing');
assert(!htmlAll.includes('<script>'), 'XSS text was not escaped');
assert(htmlAll.includes('&lt;script&gt;'), 'escaped text missing');

// 2. Dismissing Codex Low-Spend hides it and survives a simulated same-tab reload.
const lowSig = mod.buildSignature('lowspend', sgAll, bmAll);
const clicked = mod.handleDismissClick({{ dataset: {{ bannerKey: 'lowspend', bannerSig: lowSig }} }});
assert.strictEqual(clicked, true);
assert(Object.keys(storage._dump()).includes(mod.STORAGE_KEY), 'sessionStorage key not written');

// Simulate page reload in same tab (fresh VM, same sessionStorage).
mod = loadModule(storage);
const bmLowOnly = {{
  copy: {{ activePlatform: 'codex' }},
  lowOn: true,
  maintOn: false,
  scope: 'global',
  failoverBanner: null,
  warnBanner: null,
  lowSpendBanner: {{ title: 'Low-Spend', body: 'Active on Codex' }},
  maintBanner: null
}};
assert.strictEqual(mod.buildBannersHtml(bmLowOnly, sgAll, {{}}, {{}}, esc), '', 'dismissed lowspend should stay hidden across reload');

// 3. Escalation: lowspend -> maint MUST show maint immediately.
const bmMaint = Object.assign({{}}, bmLowOnly, {{
  maintOn: true,
  maintBanner: {{ title: 'MAINTENANCE', body: 'Incident-watch only' }}
}});
const htmlMaint = mod.buildBannersHtml(bmMaint, sgAll, {{}}, {{}}, esc);
assert(htmlMaint.includes('data-banner-key="maint"'), 'maint banner must appear on escalation');
assert(!htmlMaint.includes('data-banner-key="lowspend"'), 'same lowspend stays dismissed');

// 4. Escalation: lowspend manual -> auto re-shows lowspend.
const sgAuto = Object.assign({{}}, sgAll, {{ auto_triggered: true }});
const htmlAuto = mod.buildBannersHtml(bmLowOnly, sgAuto, {{}}, {{}}, esc);
assert(htmlAuto.includes('data-banner-key="lowspend"'), 'manual -> auto must re-show lowspend');

// 5. Escalation: new pack changes signature and re-shows lowspend.
const sgClaude = Object.assign({{}}, sgAll, {{
  active_pack: {{ id: 'claude', name: 'Claude' }},
  active_platform: 'claude'
}});
const bmClaude = Object.assign({{}}, bmLowOnly, {{ copy: {{ activePlatform: 'claude' }} }});
const htmlClaude = mod.buildBannersHtml(bmClaude, sgClaude, {{}}, {{}}, esc);
assert(htmlClaude.includes('data-banner-key="lowspend"'), 'new pack must re-show lowspend');

// 6. Escalation: warn95 dismissed at 95% re-shows at 98%, 100%, and rate-limit.
const sgW95 = {{ active_pack: {{ id: 'codex' }}, active_platform: 'codex', low_spend_scope: 'none', primary_peak_pct: 95 }};
const bmW95 = {{ copy: {{ activePlatform: 'codex' }}, lowOn: false, maintOn: false, scope: 'none', warnBanner: {{ title: '95%', body: 'warn' }} }};
const w95Sig = mod.buildSignature('warn95', sgW95, bmW95);
mod.dismissBanner('warn95', w95Sig);
assert.strictEqual(mod.buildBannersHtml(bmW95, sgW95, {{}}, {{}}, esc), '');
assert(mod.buildBannersHtml(bmW95, Object.assign({{}}, sgW95, {{ primary_peak_pct: 98 }}), {{}}, {{}}, esc).includes('data-banner-key="warn95"'));
assert(mod.buildBannersHtml(bmW95, Object.assign({{}}, sgW95, {{ primary_peak_pct: 100 }}), {{}}, {{}}, esc).includes('data-banner-key="warn95"'));
assert(mod.buildBannersHtml(bmW95, Object.assign({{}}, sgW95, {{ rate_limit_detected: true }}), {{}}, {{}}, esc).includes('data-banner-key="warn95"'));

// 7. Escalation: failover target change re-shows failover banner.
const sgFo1 = {{ active_pack: {{ id: 'codex' }}, active_platform: 'codex', low_spend_scope: 'platform:codex', recommended_failover_pack: {{ id: 'claude', name: 'Claude' }} }};
const bmFo = {{ copy: {{ activePlatform: 'codex' }}, lowOn: false, maintOn: false, scope: 'platform:codex', failoverBanner: {{ title: 'FO', body: 'fo' }} }};
mod.dismissBanner('failover', mod.buildSignature('failover', sgFo1, bmFo));
assert.strictEqual(mod.buildBannersHtml(bmFo, sgFo1, {{}}, {{}}, esc), '');
const sgFo2 = Object.assign({{}}, sgFo1, {{ recommended_failover_pack: {{ id: 'openrouter', name: 'OpenRouter' }} }});
assert(mod.buildBannersHtml(bmFo, sgFo2, {{}}, {{}}, esc).includes('data-banner-key="failover"'));

// 8. Overload snooze window is honored.
assert.strictEqual(mod.buildBannersHtml({{}}, {{}}, wgOver, {{ overloadSnoozedUntil: Date.now() + 60000 }}, esc), '');

// 9. Graceful fallback when sessionStorage throws.
const badMod = loadModule(makeStorage(true));
const badSig = badMod.buildSignature('lowspend', sgAll, bmLowOnly);
assert.strictEqual(badMod.dismissBanner('lowspend', badSig), true);
assert.strictEqual(badMod.isDismissed('lowspend', badSig), true);

console.log('ALL_OK');
"""
        with tempfile.TemporaryDirectory() as tmp:
            script = pathlib.Path(tmp) / "run_test.js"
            script.write_text(harness, encoding="utf-8")
            proc = subprocess.run(
                [node, str(script)],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"node harness failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            self.assertIn("ALL_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
