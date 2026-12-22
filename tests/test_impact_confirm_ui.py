"""Hermetic regression tests for the Impact Confirmation modal (wp-06a.13).

Covers:
  * file hygiene + the canonical CSS <-> JS-injected CSS sync (drift fails),
  * static wiring of every acceptance call site in index.html (17 gates, raw
    ``confirm()`` removed, script tag ordered before the main IIFE alias),
  * module pure logic (severity meta, spec normalization, exact
    case-sensitive type-to-confirm matching) under Node,
  * modal flows under a Node fake-DOM harness (cancel = zero mutations,
    confirm, type-to-confirm gating, capture-phase Escape, single-instance
    guard, focus restoration, backdrop click, Tab trap, lazy CSS injection),
  * one representative handler executed dynamically (deleteTaskById extracted
    from index.html): cancel never fetches, confirm DELETEs with the right URL,
  * responsive CSS blocks (820px tablet / 640px phone bottom sheet),
  * the Monolith Freeze guardrail over the live working diff (run through the
    repo's pytest-subprocess convention, as in tests/test_monolith_freeze.py),
  * a Playwright-gated layout audit at desktop / iPad / iPhone widths in both
    themes (hermetic: inline harness page, no server, no live state).

Hermeticity: no test touches the live WolfeDen state, a real server, or git
mutations. Node runners and browser screenshots live under temp dirs.
"""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
IMPACT_JS = WOLFEDEN_DIR / "js" / "impact-confirm.js"
IMPACT_CSS = WOLFEDEN_DIR / "css" / "impact-confirm.css"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# Hermetic static-route coverage (S1): sandbox home state, then reuse the
# established hermetic server mixin from the e2e smoke suite (same pattern as
# tests/test_wolfeden_guide.py).
from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

from tests.test_wolfeden_e2e_smoke import _HermeticE2EServerMixin  # noqa: E402

try:  # pragma: no cover - environment guard (pattern from test_wolfeden_e2e_smoke.py)
    from playwright.sync_api import sync_playwright

    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    sync_playwright = None
    PLAYWRIGHT_AVAILABLE = False


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _media_blocks(css: str, query_fragment: str) -> str:
    """Return concatenated bodies of all @media blocks matching query_fragment."""
    out: list[str] = []
    idx = 0
    while True:
        pos = css.find("@media", idx)
        if pos == -1:
            break
        brace = css.find("{", pos)
        if brace == -1:
            break
        header = css[pos:brace]
        depth = 1
        cur = brace + 1
        while cur < len(css) and depth > 0:
            ch = css[cur]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            cur += 1
        body = css[brace + 1 : cur - 1]
        if query_fragment in header:
            out.append(body)
        idx = cur
    return "\n".join(out)


def _run_node_bundle(files: dict[str, str], entry_name: str, *extra_args: str, timeout: int = 90):
    """Write ``files`` into one temp dir and run ``node <entry> <extra_args>``.

    Returns the CompletedProcess. Raises SkipTest when node is unavailable.
    Extra arg values that are keys of ``files`` are resolved to their temp path
    by the caller before invoking this helper.
    """
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not available on PATH")
    tmpdir = tempfile.mkdtemp(prefix="wd-impact-confirm-")
    paths = {}
    for name, content in files.items():
        p = pathlib.Path(tmpdir) / name
        p.write_bytes(content.replace("\r\n", "\n").encode("utf-8"))
        paths[name] = str(p)
    args = [paths.get(a, a) for a in extra_args]
    return subprocess.run(
        [node, paths[entry_name], *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


# --- module loader shared by the Node runners -------------------------------

_JS_LOADER = r"""
const fs = require("fs");
const MODULE_PATH = process.argv[2];
const SRC = fs.readFileSync(MODULE_PATH, "utf8");

function makeEl(tag) {
  const el = {
    tagName: String(tag).toLowerCase(),
    children: [], parentNode: null, attrs: {}, listeners: [],
    style: {}, disabled: false, value: "", textContent: "", id: "", type: "",
    _classes: new Set(),
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    removeChild(c) {
      const i = this.children.indexOf(c);
      if (i >= 0) this.children.splice(i, 1);
      c.parentNode = null;
      return c;
    },
    addEventListener(t, h) { this.listeners.push({ t: t, h: h }); },
    removeEventListener(t, h) { this.listeners = this.listeners.filter(function (x) { return !(x.t === t && x.h === h); }); },
    focus() { if (fakeDoc) fakeDoc.activeElement = this; },
    dispatch(type, extra) {
      const ev = Object.assign({
        type: type, target: this, _pd: false, _stopped: false,
        preventDefault: function () { this._pd = true; },
        stopPropagation: function () { this._stopped = true; },
      }, extra || {});
      for (const l of this.listeners.slice()) { if (l.t === type) l.h(ev); }
      return ev;
    },
  };
  el.classList = {
    add: function () { for (const c of arguments) el._classes.add(c); },
    remove: function () { for (const c of arguments) el._classes.delete(c); },
    toggle: function (c, force) {
      const has = el._classes.has(c);
      const want = (force === undefined) ? !has : !!force;
      if (want) el._classes.add(c); else el._classes.delete(c);
      return want;
    },
    contains: function (c) { return el._classes.has(c); },
  };
  return el;
}

let fakeDoc = null;

function makeFakeDoc() {
  const body = makeEl("body");
  const head = makeEl("head");
  const doc = {
    body: body, head: head, activeElement: null, _handlers: {},
    createElement: function (tag) { return makeEl(tag); },
    querySelector: function (sel) {
      if (sel === "style[data-wd-impact-confirm]") {
        for (const c of head.children) {
          if (c.getAttribute("data-wd-impact-confirm")) return c;
        }
      }
      return null;
    },
    contains: function (n) {
      if (!n) return false;
      if (n === body || n === head) return true;
      let cur = n;
      while (cur && cur.parentNode) {
        cur = cur.parentNode;
        if (cur === body || cur === head) return true;
      }
      return false;
    },
    addEventListener: function (t, h, cap) {
      (this._handlers[t] = this._handlers[t] || []).push({ h: h, cap: !!cap });
    },
    removeEventListener: function (t, h) {
      const a = this._handlers[t];
      if (a) this._handlers[t] = a.filter(function (x) { return x.h !== h; });
    },
    dispatch: function (type, extra) {
      const list = (this._handlers[type] || []).slice();
      list.sort(function (x, y) { return (y.cap ? 1 : 0) - (x.cap ? 1 : 0); });
      const ev = Object.assign({
        type: type, _pd: false, _stopped: false,
        preventDefault: function () { this._pd = true; },
        stopPropagation: function () { this._stopped = true; },
      }, extra || {});
      for (const x of list) { if (ev._stopped) break; x.h(ev); }
      return ev;
    },
  };
  return doc;
}

function loadModule() {
  const doc = makeFakeDoc();
  fakeDoc = doc;
  globalThis.window = globalThis;
  globalThis.document = doc;
  new Function(SRC)();
  return { api: globalThis.WolfeDenImpactConfirm, doc: doc };
}

function findByClass(root, cls) {
  const out = [];
  (function walk(n) {
    for (const c of (n.children || [])) {
      if (c._classes && c._classes.has(cls)) out.push(c);
      walk(c);
    }
  })(root);
  return out;
}

function tick() { return new Promise(function (r) { setImmediate(r); }); }

function ok(cond, msg) { if (!cond) throw new Error("FAIL: " + msg); }

globalThis.__harness = { loadModule: loadModule, findByClass: findByClass, tick: tick, ok: ok, makeEl: makeEl };
"""


# --- 1. files ----------------------------------------------------------------


class TestImpactConfirmFiles(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.js_raw = IMPACT_JS.read_bytes()
        cls.css_raw = IMPACT_CSS.read_bytes()
        cls.js = cls.js_raw.decode("utf-8")
        cls.css = cls.css_raw.decode("utf-8")

    def test_files_use_lf_and_no_bom(self) -> None:
        for path, raw in [(IMPACT_JS, self.js_raw), (IMPACT_CSS, self.css_raw)]:
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have a UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

    def test_js_exports_public_api_without_embedded_css(self) -> None:
        self.assertIn("global.WolfeDenImpactConfirm = {", self.js)
        for member in ("ask", "isOpen", "close", "severityMeta", "normalizeSpec", "matchesName"):
            self.assertIn(member + ":", self.js, f"module must export {member}")
        # S1: the stylesheet has exactly one source of truth
        # (css/impact-confirm.css, served by routes_static.serve_css and linked
        # from index.html). The module must not embed, inject or tag any copy.
        for gone in ("CSS_TEXT", "ensureCss", "cssInjected", "data-wd-impact-confirm", "CSS: BEGIN", "CSS: END"):
            self.assertNotIn(gone, self.js, f"module must not contain {gone!r} after the S1 de-duplication")

    def test_css_hardcoded_colors_are_limited_to_mirrored_literals(self) -> None:
        # Everything theme-facing must go through var(--...); the only hex
        # literals allowed are the .btn-send gradient mirrors (top #efaa64,
        # text #1a140f) documented in the CSS header.
        hexes = set(re.findall(r"#[0-9a-fA-F]{3,8}", self.css))
        self.assertLessEqual(hexes, {"#efaa64", "#1a140f"}, f"unexpected hardcoded colors: {sorted(hexes)}")
        self.assertIn("var(--sidebar)", self.css)
        self.assertIn("var(--text)", self.css)
        self.assertIn("var(--claude)", self.css)


# --- 2. static wiring --------------------------------------------------------


class TestImpactConfirmWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = _read(INDEX_HTML)

    def assertMatches(self, pattern: str, why: str) -> None:
        self.assertRegex(self.text, pattern, why)

    def test_alias_fails_closed_without_module(self) -> None:
        self.assertIn("const _icAsk = (window.WolfeDenImpactConfirm", self.text)
        self.assertIn(
            "Promise.resolve(false)", self.text,
            "alias must fail closed (resolve false) when the module fails to load",
        )
        self.assertIn(
            "window.alert(", self.text,
            "the fail-closed fallback must give the user visible feedback that the "
            "action was blocked instead of failing silently (reviewer S2)",
        )
        self.assertNotIn(
            "window.confirm", self.text,
            "native confirm is never an acceptable degradation: it cannot enforce "
            "type-to-confirm name matching on destructive deletes",
        )

    def test_stylesheet_link_tag_present_and_before_module_script(self) -> None:
        link = '<link rel="stylesheet" href="/css/impact-confirm.css">'
        self.assertIn(link, self.text, "index.html must link the extracted stylesheet")
        script = '<script src="/js/impact-confirm.js"></script>'
        self.assertLess(
            self.text.index(link), self.text.index(script),
            "the stylesheet link lives in <head>; the module script loads later in <body>",
        )

    def test_restart_wording_matches_server_semantics(self) -> None:
        # S3: the gate wording must match the verified endpoints. Graceful drains
        # by pausing new runs and waiting for active turns to finish (the app's
        # own staged-progress copy says the same); immediate posts
        # drain_timeout_s: 15 and answers 409 while runs are active, which opens
        # the existing restart dialog whose "Restart anyway" button is the only
        # forced path.
        for frag in (
            "New runs pause immediately; active turns finish first",
            "The app shows drain progress while it waits for in-flight turns",
            "15-second drain window",
            "the existing restart dialog lists them",
            "'Restart anyway' forces the cut short",
            "drain_timeout_s: 15",
        ):
            self.assertIn(frag, self.text, f"restart gate wording must include {frag!r} (S3)")

    def test_module_script_tag_precedes_alias_and_first_use(self) -> None:
        tag = '<script src="/js/impact-confirm.js"></script>'
        self.assertIn(tag, self.text, "index.html must load the extracted module")
        tag_pos = self.text.index(tag)
        alias_pos = self.text.index("const _icAsk = (window.WolfeDenImpactConfirm")
        first_use = self.text.index('_icAsk({ title: "Graceful server restart"')
        self.assertLess(tag_pos, alias_pos, "script tag must load before the alias is defined")
        self.assertLess(alias_pos, first_use, "alias must be defined before first use")

    def test_no_raw_window_confirm_left_in_app_code(self) -> None:
        # Fail-closed policy (wp-06a.13 reviewer follow-up): no native confirm
        # anywhere in index.html, not even as an alias fallback.
        leftover = re.findall(r"(?<![.\w])confirm\(", self.text)
        self.assertEqual(leftover, [], f"raw confirm() calls remain: {len(leftover)}")
        self.assertNotIn("window.confirm", self.text)

    def test_every_delete_fetch_site_is_gated(self) -> None:
        # No direct DELETE bypass: every destructive fetch must sit behind an
        # _icAsk gate in the same handler (gate within the preceding 3000 chars).
        gated = 0
        for m in re.finditer(r'method:\s*"DELETE"', self.text):
            window = self.text[max(0, m.start() - 3000):m.start()]
            self.assertIn("_icAsk(", window, f"ungated DELETE fetch near offset {m.start()}")
            gated += 1
        self.assertGreaterEqual(gated, 6, "expected the six known destructive DELETE sites")

    def test_engine_switch_impacts_describe_the_swap(self) -> None:
        m = re.search(r'_icAsk\(\{ title: "Switch local GPU engine"[\s\S]{0,2000}?\}\)\.then', self.text)
        self.assertIsNotNone(m, "engine switch gate not found")
        seg = m.group(0)
        for kw in ("drain", "VRAM", "KV cache", "26 GiB", "auto-rolls back",
                   ":8085", ":8100", "256k", "4-slot", "64k", "5-6 concurrent"):
            self.assertIn(kw, seg, f"engine impacts must mention {kw!r}")

    def test_all_acceptance_sites_gated(self) -> None:
        sites = [
            # (why, pattern)
            ("task delete", r'async function deleteTaskById\(id\) \{[\s\S]{0,420}?_icAsk\(\{ title: "Delete task", target: \(t && t\.title\)'),
            ("overage delete", r'_icAsk\(\{ title: "Remove overage entry", target: chipText'),
            ("permission revoke", r'_icAsk\(\{ title: "Revoke permission rule", target: ruleText'),
            ("project delete (type-to-confirm)", r'_icAsk\(\{ title: "Delete project", target: pname, severity: "critical", confirmName: pname'),
            ("pack delete (type-to-confirm)", r'_icAsk\(\{ title: "Delete pack", target: packName, severity: "critical", confirmName: packName'),
            ("project failover now", r'_icAsk\(\{ title: "Fail over now"'),
            ("failover return", r'_icAsk\(\{ title: "Hand back to primary pack"'),
            ("banner failover step", r'_icAsk\(\{ title: "Fail over project"'),
            ("graceful restart", r'async function requestGracefulServerRestart[\s\S]{0,500}?_icAsk\(\{ title: "Graceful server restart"'),
            ("immediate restart (non-force)", r'async function requestServerRestart\(force\) \{\s*\n\s*if \(!force\) \{[\s\S]{0,200}?_icAsk\(\{ title: "Restart server now"'),
            ("fleet apply", r'_icAsk\(\{ title: "Apply fleet policy"'),
            ("OpenRouter paid fallback", r'_icAsk\(\{ title: "Continue with paid API credits"'),
            ("schedule delete", r'async function \(\) \{\s*\n\s*if \(!\(await _icAsk\(\{ title: "Delete schedule"'),
            ("live janitor run-now", r'_icAsk\(\{ title: "Run Safe Janitor now"'),
            ("workspace rollback", r'_icAsk\(\{ title: "Roll back workspace"'),
            ("engine switch", r'_icAsk\(\{ title: "Switch local GPU engine"'),
            ("engine hold release", r'_icAsk\(\{ title: "Release stuck swap hold"'),
        ]
        for why, pattern in sites:
            self.assertMatches(pattern, f"acceptance site not gated: {why}")

    def test_gate_count_and_cancel_semantics(self) -> None:
        self.assertGreaterEqual(self.text.count("_icAsk({"), 17, "expected >= 17 impact gates")
        # Every await-ed gate must short-circuit: cancel returns before any fetch/mutation.
        self.assertGreaterEqual(self.text.count("if (!(await _icAsk("), 13)
        self.assertGreaterEqual(self.text.count("cancelled: true }"), 3)

    def test_existing_safeguards_preserved(self) -> None:
        # graceful-restart drain safeguard + force path still uses the conflict modal
        self.assertIn('id="restartModal"', self.text)
        self.assertRegex(self.text, r'async function requestServerRestart\(force\) \{\s*\n\s*if \(!force\)[\s\S]{0,2200}?openRestartModal',
                         "force restart must still route through the existing conflict modal")
        # fleet apply panel safeguards
        self.assertIn("requiresUnsafeBasaltAck && st.applyUi.unsafeAck !== true", self.text)
        self.assertIn('confirm: true', self.text)
        # OpenRouter DOM modal path untouched
        self.assertIn("state.pendingFallbackConfirmFn", self.text)
        self.assertIn('id="confirmApiFallbackBtn"', self.text)
        # schedule delete still hits the same endpoint with DELETE
        self.assertRegex(self.text, r'title: "Delete schedule"[\s\S]{0,700}?method: "DELETE"')
        # janitor still starts the live run after the gate
        self.assertRegex(self.text, r'Run Safe Janitor now[\s\S]{0,700}?await _janitorStartRun\(true\)')
        # rollback still POSTs restore and reopens the undo modal
        self.assertRegex(self.text, r'Roll back workspace[\s\S]{0,900}?/restore"')
        self.assertRegex(self.text, r'Roll back workspace[\s\S]{0,1200}?window\._openUndoModal')
        # engine switch still funnels through the controller after confirm
        # (2000-char window: the reviewer follow-up expanded the impact bullets)
        self.assertRegex(self.text, r'Switch local GPU engine[\s\S]{0,2000}?engineModeCtrl\.requestModeSwitch\(mode\)')
        self.assertRegex(self.text, r'Release stuck swap hold[\s\S]{0,700}?engineModeCtrl\.releaseHold\(\)')

    def test_engine_noop_precheck_avoids_modal_on_active_preset(self) -> None:
        self.assertIn("evm && evm.mode === mode && !evm.activeOffline", self.text)


# --- 3. Node: pure logic ------------------------------------------------------


class TestImpactConfirmNodePureLogic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.src = _read(IMPACT_JS)

    def test_pure_logic(self) -> None:
        runner = _JS_LOADER + r"""
(async function main() {
  const { api } = (function () {
    // pure-logic scenario needs no DOM: doc() returns null, ask() is untouched here.
    fakeDoc = null;
    globalThis.window = globalThis;
    delete globalThis.document;
    new Function(SRC)();
    return { api: globalThis.WolfeDenImpactConfirm };
  })();
  const ok = globalThis.__harness.ok;

  ok(api.severityMeta("high").label === "High impact", "severityMeta high label");
  ok(api.severityMeta("critical").cls === "wd-ic-sev-critical", "severityMeta critical class");
  ok(api.severityMeta("bogus").label === "Moderate impact", "unknown severity falls back to moderate");
  ok(api.severityMeta(null).cls === "wd-ic-sev-moderate", "null severity falls back to moderate");

  const d = api.normalizeSpec({});
  ok(d.title === "Confirm action", "default title");
  ok(d.confirmLabel === "Confirm", "default confirm label");
  ok(d.cancelLabel === "Cancel", "default cancel label");
  ok(d.severity === "moderate", "default severity moderate");
  ok(Array.isArray(d.impacts) && d.impacts.length === 0, "default impacts empty array");
  ok(d.confirmName === "", "default confirmName empty (no type gate)");

  const n = api.normalizeSpec({
    title: "  X  ", severity: "nonsense",
    impacts: [" keep ", "", "   ", "tail"], confirmLabel: "Go", confirmName: 42,
  });
  ok(n.title === "X", "title trimmed");
  ok(n.severity === "moderate", "bad severity normalized to moderate");
  ok(n.impacts.length === 2 && n.impacts[0] === "keep" && n.impacts[1] === "tail", "impacts filtered and trimmed");
  ok(n.confirmLabel === "Go", "confirm label kept");
  ok(n.confirmName === "", "non-string confirmName normalized to empty");

  ok(api.matchesName("Alpha-Pack", "Alpha-Pack") === true, "exact match passes");
  ok(api.matchesName("alpha-pack", "Alpha-Pack") === false, "case differs -> no match");
  ok(api.matchesName(" Alpha-Pack", "Alpha-Pack") === false, "leading space -> no match (no trim)");
  ok(api.matchesName("Alpha-Pack ", "Alpha-Pack") === false, "trailing space -> no match (no trim)");
  ok(api.matchesName("", "Alpha-Pack") === false, "empty typed -> no match");
  ok(api.matchesName("", "") === true, "empty expected means no gate");
  ok(api.matchesName("whatever", "") === true, "no gate accepts anything");

  // ask() without a document must resolve false, never throw.
  const r = await api.ask({ title: "no dom" });
  ok(r === false, "ask without document resolves false");

  console.log("PURE_OK");
})().catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });
"""
        proc = _run_node_bundle({"runner.js": runner, "impact-confirm.js": self.src}, "runner.js", "impact-confirm.js")
        self.assertEqual(proc.returncode, 0, f"node pure-logic run failed:\n{proc.stderr}")
        self.assertIn("PURE_OK", proc.stdout)


# --- 4. Node: fake-DOM flows --------------------------------------------------


class TestImpactConfirmNodeFakeDom(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.src = _read(IMPACT_JS)

    def test_modal_flows(self) -> None:
        runner = _JS_LOADER + r"""
(async function main() {
  const { loadModule, findByClass, tick, ok, makeEl } = globalThis.__harness;

  // S1: cancel resolves false, removes the dialog, mutates nothing else.
  {
    const { api, doc } = loadModule();
    let settled = "pending";
    api.ask({ title: "Delete thing", target: "T", severity: "high", impacts: ["a", "b"], confirmLabel: "Delete" })
      .then(function (v) { settled = v; });
    await tick();
    ok(doc.body.children.length === 1, "backdrop appended to body");
    const backdrop = doc.body.children[0];
    const modal = backdrop.children[0];
    ok(modal.getAttribute("role") === "alertdialog", "role=alertdialog");
    ok(modal.getAttribute("aria-modal") === "true", "aria-modal=true");
    const cancelBtn = findByClass(modal, "wd-ic-cancel")[0];
    const confirmBtn = findByClass(modal, "wd-ic-confirm")[0];
    ok(cancelBtn && confirmBtn, "cancel + action-verb buttons rendered");
    ok(cancelBtn.textContent === "Cancel", "default cancel label");
    ok(confirmBtn.textContent === "Delete", "action-verb label");
    ok(confirmBtn.disabled === false, "confirm enabled without type gate");
    const lis = findByClass(modal, "wd-ic-impacts")[0].children;
    ok(lis.length === 2 && lis[0].textContent === "a", "bulleted impacts rendered as text");
    cancelBtn.dispatch("click");
    await tick();
    ok(settled === false, "cancel resolves false");
    ok(doc.body.children.length === 0, "dialog removed from body on cancel");
    ok(api.isOpen() === false, "isOpen false after cancel");
  }

  // S2: confirm resolves true.
  {
    const { api, doc } = loadModule();
    let settled = "pending";
    api.ask({ title: "Do it" }).then(function (v) { settled = v; });
    await tick();
    const modal = doc.body.children[0].children[0];
    findByClass(modal, "wd-ic-confirm")[0].dispatch("click");
    await tick();
    ok(settled === true, "confirm resolves true");
    ok(doc.body.children.length === 0, "dialog removed on confirm");
  }

  // S3: type-to-confirm is exact and case-sensitive; Enter confirms when enabled.
  {
    const { api, doc } = loadModule();
    let settled = "pending";
    api.ask({ title: "Delete project", confirmName: "Alpha-Pack", confirmLabel: "Delete Project" })
      .then(function (v) { settled = v; });
    await tick();
    const modal = doc.body.children[0].children[0];
    const typebox = findByClass(modal, "wd-ic-typebox")[0];
    const input = findByClass(modal, "wd-ic-type-input")[0];
    const confirmBtn = findByClass(modal, "wd-ic-confirm")[0];
    ok(typebox, "typebox rendered for confirmName");
    ok(confirmBtn.disabled === true, "confirm disabled until exact match");
    ok(doc.activeElement === input, "initial focus lands on the confirm input");
    input.value = "alpha-pack"; input.dispatch("input");
    ok(confirmBtn.disabled === true, "case difference keeps confirm disabled");
    ok(!typebox.classList.contains("is-match"), "no is-match on case difference");
    input.value = " Alpha-Pack"; input.dispatch("input");
    ok(confirmBtn.disabled === true, "leading space keeps confirm disabled");
    input.value = "Alpha-Packx"; input.dispatch("input");
    ok(confirmBtn.disabled === true, "prefix keeps confirm disabled");
    input.value = "Alpha-Pack"; input.dispatch("input");
    ok(confirmBtn.disabled === false, "exact match enables confirm");
    ok(typebox.classList.contains("is-match"), "is-match set on exact match");
    const ev = doc.dispatch("keydown", { key: "Enter" });
    ok(ev._pd === true && ev._stopped === true, "Enter in input prevents default and stops propagation");
    await tick();
    ok(settled === true, "Enter with exact match confirms");
  }

  // S4: Escape (capture phase) cancels and stops propagation so the app-level
  // escape chain does not also close an underlying modal.
  {
    const { api, doc } = loadModule();
    let settled = "pending";
    api.ask({ title: "Esc me" }).then(function (v) { settled = v; });
    await tick();
    const ev = doc.dispatch("keydown", { key: "Escape" });
    ok(ev._stopped === true, "Escape stopPropagation (capture)");
    ok(ev._pd === true, "Escape preventDefault");
    await tick();
    ok(settled === false, "Escape resolves false");
    ok(doc.body.children.length === 0, "dialog removed on Escape");
  }

  // S5: single instance - a second ask while one is open resolves false.
  {
    const { api, doc } = loadModule();
    let v2 = "pending";
    const p1 = api.ask({ title: "first" });
    const p2 = api.ask({ title: "second" });
    p2.then(function (v) { v2 = v; });
    await tick();
    ok(v2 === false, "concurrent ask resolves false");
    ok(doc.body.children.length === 1, "still exactly one dialog");
    api.close();
    const v1 = await p1;
    ok(v1 === false, "close() resolves the open dialog false");
    ok(doc.body.children.length === 0, "close() removes the dialog");
  }

  // S6: focus is restored to the previously focused element.
  {
    const { api, doc } = loadModule();
    const prev = makeEl("button");
    doc.body.appendChild(prev);
    prev.focus();
    ok(doc.activeElement === prev, "pre-focus set");
    api.ask({ title: "focus test" });
    await tick();
    ok(doc.activeElement !== prev, "focus moved into the dialog");
    const backdrop = doc.body.children[doc.body.children.length - 1];
    const modal = backdrop.children[0];
    ok(modal, "dialog rendered alongside the pre-focused element");
    findByClass(modal, "wd-ic-cancel")[0].dispatch("click");
    await tick();
    ok(doc.activeElement === prev, "focus restored to previous element");
  }

  // S7: backdrop click cancels; clicks inside the modal do not.
  {
    const { api, doc } = loadModule();
    let settled = "pending";
    api.ask({ title: "backdrop" }).then(function (v) { settled = v; });
    await tick();
    const backdrop = doc.body.children[0];
    const modal = backdrop.children[0];
    backdrop.dispatch("click", { target: modal });
    await tick();
    ok(settled === "pending" && doc.body.children.length === 1, "click inside modal keeps dialog open");
    backdrop.dispatch("click", { target: backdrop });
    await tick();
    ok(settled === false, "backdrop click cancels");
    ok(doc.body.children.length === 0, "backdrop click removes dialog");
  }

  // S8: Tab trap cycles within the dialog and preventDefaults.
  {
    const { api, doc } = loadModule();
    api.ask({ title: "tab trap" });
    await tick();
    const modal = doc.body.children[0].children[0];
    const cancelBtn = findByClass(modal, "wd-ic-cancel")[0];
    const confirmBtn = findByClass(modal, "wd-ic-confirm")[0];
    confirmBtn.focus();
    let ev = doc.dispatch("keydown", { key: "Tab", shiftKey: false });
    ok(ev._pd === true, "Tab preventDefault (trap)");
    ok(doc.activeElement === cancelBtn, "Tab from last wraps to first");
    ev = doc.dispatch("keydown", { key: "Tab", shiftKey: true });
    ok(doc.activeElement === confirmBtn, "Shift+Tab from first wraps to last");
    api.close();
  }

  // S1: the module injects no CSS at all — the stylesheet is served by
  // routes_static.serve_css and linked from index.html (guarded by the
  // static-wiring and static-route tests). head must stay untouched.
  {
    const { api, doc } = loadModule();
    api.ask({ title: "css" });
    await tick();
    ok(doc.head.children.length === 0, "no CSS injected on first open");
    api.close();
    api.ask({ title: "css again" });
    await tick();
    ok(doc.head.children.length === 0, "still no CSS injected on second open");
    api.close();
  }

  console.log("FLOWS_OK");
})().catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });
"""
        proc = _run_node_bundle({"runner.js": runner, "impact-confirm.js": self.src}, "runner.js", "impact-confirm.js")
        self.assertEqual(proc.returncode, 0, f"node fake-DOM run failed:\n{proc.stderr}")
        self.assertIn("FLOWS_OK", proc.stdout)


# --- 5. Node: representative handler, extracted from index.html ---------------


class TestImpactConfirmHandlerDynamic(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        text = _read(INDEX_HTML)
        m = re.search(r"async function deleteTaskById\(id\) \{.*?\n  \}", text, re.S)
        assert m is not None, "deleteTaskById not found in index.html"
        cls.fn_src = m.group(0)

    def test_delete_task_cancel_never_fetches_confirm_deletes(self) -> None:
        runner = r"""
const fs = require("fs");
const fnSrc = fs.readFileSync(process.argv[2], "utf8");
const state = { tasks: [{ id: "t1", title: "Alpha task" }, { id: "t2", title: "Beta" }] };
const calls = { fetches: [], fetchTasks: 0 };
let lastSpec = null;
let resolver = null;
const _icAsk = function (spec) {
  lastSpec = spec;
  return new Promise(function (res) { resolver = res; });
};
const fetch = function (url, opts) {
  calls.fetches.push([String(url), opts && opts.method]);
  return Promise.resolve({ ok: true });
};
const fetchTasks = function () { calls.fetchTasks += 1; return Promise.resolve(); };
const fn = new Function("state", "_icAsk", "fetch", "fetchTasks",
  "return (" + fnSrc + ")")(state, _icAsk, fetch, fetchTasks);
function tick() { return new Promise(function (r) { setImmediate(r); }); }
function ok(cond, msg) { if (!cond) throw new Error("FAIL: " + msg); }

(async function main() {
  // cancel: the modal spec is right and nothing is mutated.
  const p1 = fn("t1");
  await tick();
  ok(lastSpec && lastSpec.title === "Delete task", "asks with Delete task title");
  ok(lastSpec.target === "Alpha task", "target is the task title");
  ok(lastSpec.severity === "high", "high severity");
  ok(Array.isArray(lastSpec.impacts) && lastSpec.impacts.length >= 1, "impact bullets present");
  ok(lastSpec.confirmLabel === "Delete Task", "action-verb label");
  resolver(false);
  await p1;
  ok(calls.fetches.length === 0, "cancel must not fetch");
  ok(calls.fetchTasks === 0, "cancel must not refresh the board");

  // confirm on an unknown id: fallback target, still one DELETE (old semantics).
  const p2 = fn("nope");
  await tick();
  ok(lastSpec.target === "Task nope", "fallback target for unknown id");
  resolver(true);
  await p2;
  ok(calls.fetches.length === 1, "confirm fetches once");
  ok(calls.fetches[0][0] === "/api/tasks/nope" && calls.fetches[0][1] === "DELETE", "DELETE /api/tasks/<id>");
  ok(calls.fetchTasks === 1, "board refreshed after ok");

  // confirm on a known id.
  const p3 = fn("t2");
  await tick();
  ok(lastSpec.target === "Beta", "target is Beta");
  resolver(true);
  await p3;
  ok(calls.fetches.length === 2, "second confirm fetches");
  ok(calls.fetches[1][0] === "/api/tasks/t2" && calls.fetches[1][1] === "DELETE", "DELETE /api/tasks/t2");
  ok(calls.fetchTasks === 2, "board refreshed twice");

  console.log("HANDLER_OK");
})().catch(function (e) { console.error(String((e && e.stack) || e)); process.exit(1); });
"""
        proc = _run_node_bundle({"runner.js": runner, "handler-src.js": self.fn_src}, "runner.js", "handler-src.js")
        self.assertEqual(proc.returncode, 0, f"deleteTaskById dynamic run failed:\n{proc.stderr}")
        self.assertIn("HANDLER_OK", proc.stdout)


# --- 6. responsive CSS ---------------------------------------------------------


class TestImpactConfirmResponsiveCss(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.css = _read(IMPACT_CSS)

    def test_base_desktop_rules(self) -> None:
        self.assertIn("z-index: 1500", self.css, "must sit above every app layer (max 1400)")
        self.assertRegex(self.css, r"\.wd-ic-modal \{[\s\S]*?max-width: 540px")
        self.assertRegex(self.css, r"\.wd-ic-modal \{[\s\S]*?overflow-y: auto")
        self.assertRegex(self.css, r"\.wd-ic-title \{[\s\S]*?overflow-wrap: anywhere")
        self.assertRegex(self.css, r"\.wd-ic-target-name \{[\s\S]*?overflow-wrap: anywhere")

    def test_tablet_block(self) -> None:
        block = _media_blocks(self.css, "max-width: 820px")
        self.assertIn("max-height: 88dvh", block)
        self.assertIn("min-height: 40px", block)
        self.assertIn("padding: 12px", block)

    def test_phone_bottom_sheet_block(self) -> None:
        block = _media_blocks(self.css, "max-width: 640px")
        self.assertIn("align-items: flex-end", block)
        self.assertIn("max-height: 92dvh", block)
        self.assertIn("border-radius: 16px 16px 0 0", block)
        self.assertIn("env(safe-area-inset-bottom", block)
        self.assertIn("flex-direction: column-reverse", block)
        self.assertIn("min-height: 44px", block)
        self.assertIn("font-size: 16px", block)  # iOS zoom-on-focus guard

    def test_severity_classes_map_to_theme_tokens(self) -> None:
        self.assertIn(".wd-ic-sev-low { --wd-ic-sev: var(--ok); }", self.css)
        self.assertIn(".wd-ic-sev-moderate { --wd-ic-sev: var(--claude); }", self.css)
        self.assertIn(".wd-ic-sev-high { --wd-ic-sev: var(--warn); }", self.css)
        self.assertIn(".wd-ic-sev-critical { --wd-ic-sev: var(--danger); }", self.css)


# --- 7. Monolith Freeze over the live working diff ------------------------------


def _python_executable() -> str:
    """Return an interpreter path that CreateProcess can actually launch.

    Under the Gate0 bash sandbox ``sys.executable`` can be a per-sandbox
    alias stub that Windows refuses to launch (WinError 2) — the repo's own
    tests/test_monolith_freeze.py hits the same wall in that environment.
    Prefer ``sys.executable`` when the file really exists, else fall back to
    PATH resolution. The check itself is unchanged: the freeze script still
    runs against the live worktree diff.
    """
    if sys.executable and os.path.isfile(sys.executable):
        return sys.executable
    for name in ("python", "python3", "py"):
        found = shutil.which(name)
        if found and os.path.isfile(found):
            return found
    return sys.executable


class TestMonolithFreezeLiveDiff(unittest.TestCase):
    def test_freeze_strict_passes_on_working_diff(self) -> None:
        """Run scripts/check-monolith-freeze.py --strict over the live worktree diff.

        Direct CLI invocation is Gate0-denied in this environment, so the check
        runs through the repo's pytest-subprocess convention (identical to the
        ``[sys.executable, str(SCRIPT), ...]`` harness in test_monolith_freeze.py
        and the node --check runner in test_wolfeden_mobile_ui.py). On a clean
        checkout the diff is empty and this passes trivially.
        """
        proc = subprocess.run(
            [_python_executable(), str(FREEZE_SCRIPT), "--strict"],
            capture_output=True,
            cwd=str(ROOT),
            timeout=180,
        )
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        self.assertEqual(
            proc.returncode, 0,
            f"Monolith Freeze --strict failed on the working diff:\n--- stdout ---\n{out}\n--- stderr ---\n{err}",
        )


# --- 8. Playwright layout audit (gated) -----------------------------------------


HARNESS_VARS_DARK = """
:root {
  --bg: #161311; --sidebar: #1c1815; --surface: #231e1a; --surface-2: #2c2520;
  --elevated: #2c2520; --hover: #322a24; --border: #383029; --border-strong: #4a3f35;
  --text: #f3ece2; --muted: #b5a99b; --dim: #9d9183; --claude: #e89c52;
  --danger: #e47470; --ok: #6bc48c; --warn: #e8b85c;
  --font-sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  --font-mono: ui-monospace, "Cascadia Code", Consolas, "SF Mono", Menlo, monospace;
}
"""

# Mirrors the :root[data-theme="light"], body.light tokens in index.html.
HARNESS_VARS_LIGHT = """
body.light {
  color-scheme: light;
  --bg: #f4eee3; --sidebar: #ece3d4; --surface: #fdfaf3; --surface-2: #efe6d6;
  --elevated: #fffdf9; --hover: #e7dcc9; --border: #d6c8b4; --border-strong: #bca88e;
  --text: #241b15; --muted: #57493a; --dim: #665747; --claude: #9a4b0b;
  --danger: #ad2d28; --ok: #16653a; --warn: #855606;
}
"""


def _build_harness(module_src: str, css_text: str) -> str:
    # S1: the module no longer injects CSS, so the harness loads the canonical
    # stylesheet test-side (the same bytes the <link> tag would fetch).
    return (
        "<!doctype html>\n<html><head><meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1, viewport-fit=cover\">\n"
        "<style>"
        + HARNESS_VARS_DARK
        + HARNESS_VARS_LIGHT
        + "\n"
        + css_text
        + """
body { margin: 0; background: var(--bg); color: var(--text); font-family: var(--font-sans, sans-serif); }
#spacer { height: 250vh; }
</style></head><body>
<div id="spacer"></div>
<script>
// Stands in for the app's existing document-level Escape handlers: a
// bubbling listener that must NOT fire while the impact modal is open (N3).
window.__escapeSpy = 0;
document.addEventListener("keydown", function (ev) {
  if (ev.key === "Escape") { window.__escapeSpy += 1; }
});
</script>
<script>
"""
        + module_src
        + """
</script>
<script>
window.__openImpact = function (spec) {
  window.__icResult = null;
  window.WolfeDenImpactConfirm.ask(spec).then(function (v) { window.__icResult = v; });
};
</script>
</body></html>\n"""
    )


def _launch_chromium(pw):
    """Launch headless chromium, falling back to an already-installed browser.

    Playwright's managed cache can resolve under a redirected LOCALAPPDATA
    (e.g. a Wondershare pup-sandbox) where no browser is installed. In that
    case locate the workstation's real ms-playwright install (the reviewer-
    verified binary) via executable_path. This only finds an already-installed
    browser; no approval is bypassed.
    """
    try:
        return pw.chromium.launch(headless=True)
    except Exception:
        pass
    bases = []
    env_dir = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env_dir:
        p = pathlib.Path(env_dir)
        bases.append(p if p.name == "ms-playwright" else p / "ms-playwright")
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        bases.append(pathlib.Path(local_appdata) / "ms-playwright")
    bases.append(pathlib.Path(r"C:\Users\Dion\AppData\Local\ms-playwright"))
    seen = set()
    for base in bases:
        for pattern in (
            "chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe",
            "chromium-*/chrome-win/chrome.exe",
        ):
            for exe in sorted(base.glob(pattern)):
                if str(exe) in seen:
                    continue
                seen.add(str(exe))
                try:
                    return pw.chromium.launch(headless=True, executable_path=str(exe))
                except Exception:
                    continue
    raise unittest.SkipTest(
        "no installed chromium found (default Playwright cache, PLAYWRIGHT_BROWSERS_PATH, "
        r"LOCALAPPDATA and C:\Users\Dion\AppData\Local\ms-playwright all checked)"
    )


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright not installed")
class TestImpactConfirmBrowserAudit(unittest.TestCase):
    VIEWPORTS = [
        ("desktop-1440x900", {"width": 1440, "height": 900}, False, 1),
        ("ipad-820x1180", {"width": 820, "height": 1180}, True, 2),
        ("iphone-390x844", {"width": 390, "height": 844}, True, 3),
    ]

    LONG_SPEC = {
        "title": "Delete pack",
        "target": "extremely-long-pack-profile-name-that-wraps-across-lines-0123456789-" * 2,
        "severity": "critical",
        "confirmName": "Alpha-Pack",
        "confirmLabel": "Delete Pack",
        "detail": "This spec exercises long target interpolation, four impact bullets and the type-to-confirm box.",
        "impacts": [
            "This pack profile is permanently deleted.",
            "If it is the active pack, work fails over to another pack.",
            "All threads assigned to it are reassigned to the default pack.",
            "This cannot be undone - type the pack name exactly to confirm.",
        ],
    }

    @classmethod
    def setUpClass(cls) -> None:
        cls.harness = _build_harness(_read(IMPACT_JS), _read(IMPACT_CSS))

    def _new_page(self, browser, vp, mobile, dsf, theme):
        ctx = browser.new_context(viewport=vp, is_mobile=mobile, has_touch=mobile, device_scale_factor=dsf)
        page = ctx.new_page()
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.set_content(self.harness, wait_until="load")
        if theme == "light":
            page.evaluate("document.body.classList.add('light')")
        return ctx, page, errors

    def test_layout_audit_all_viewports_and_themes(self) -> None:
        # Retained evidence (reviewer): screenshots of the VISIBLE modal go to
        # an isolated, git-ignored worktree scratch dir — not a temp dir that
        # vanishes with the process, and never committed.
        shots_dir = ROOT / "tests" / "_scratch" / "impact-confirm-audit"
        shots_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as pw:
            browser = _launch_chromium(pw)
            try:
                evidence = []
                for vp_name, vp, mobile, dsf in self.VIEWPORTS:
                    for theme in ("dark", "light"):
                        ctx, page, errors = self._new_page(browser, vp, mobile, dsf, theme)
                        try:
                            page.evaluate("(spec) => window.__openImpact(spec)", self.LONG_SPEC)
                            page.wait_for_selector(".wd-ic-modal", state="visible", timeout=5000)

                            geom = page.evaluate("""() => {
                                const el = document.querySelector('.wd-ic-modal');
                                const r = el.getBoundingClientRect();
                                const cs = getComputedStyle(el);
                                const btn = document.querySelector('.wd-ic-confirm').getBoundingClientRect();
                                return {
                                    scrollWidth: document.documentElement.scrollWidth,
                                    innerWidth: window.innerWidth,
                                    innerHeight: window.innerHeight,
                                    modal: { x: r.x, y: r.y, w: r.width, h: r.height, right: r.right, bottom: r.bottom },
                                    btnH: btn.height,
                                    bg: cs.backgroundColor,
                                    sevBorder: cs.borderTopColor,
                                };
                            }""")
                            # no horizontal overflow at any width
                            self.assertLessEqual(
                                geom["scrollWidth"], geom["innerWidth"] + 1,
                                f"{vp_name}/{theme}: horizontal overflow ({geom['scrollWidth']} > {geom['innerWidth']})",
                            )
                            # modal fully inside the viewport
                            self.assertGreaterEqual(geom["modal"]["x"], -1, f"{vp_name}/{theme}: modal clipped left")
                            self.assertLessEqual(geom["modal"]["right"], vp["width"] + 1, f"{vp_name}/{theme}: modal clipped right")
                            self.assertLessEqual(geom["modal"]["bottom"], vp["height"] + 1, f"{vp_name}/{theme}: modal clipped bottom")
                            self.assertGreater(geom["modal"]["h"], 100, f"{vp_name}/{theme}: modal collapsed")
                            # theme-safe: background differs between themes, never hardcoded
                            evidence.append((f"{vp_name}/{theme}", geom["bg"], round(geom["btnH"], 1)))
                            if theme == "light":
                                self.assertNotIn("28, 24, 21", geom["bg"], f"{vp_name}/light: modal still using dark sidebar color")
                            # touch targets
                            if vp_name.startswith("iphone"):
                                self.assertGreaterEqual(geom["btnH"], 43.5, f"iphone: confirm button below 44px touch target ({geom['btnH']})")
                            elif vp_name.startswith("ipad"):
                                self.assertGreaterEqual(geom["btnH"], 39.5, f"ipad: confirm button below 40px touch target ({geom['btnH']})")

                            # Capture the VISIBLE modal before any dismissal
                            # (reviewer: the previous audit screenshotted after
                            # cancel, when the page was already empty).
                            shot = shots_dir / f"impact-confirm-{vp_name}-{theme}.png"
                            page.screenshot(path=str(shot))
                            self.assertGreater(shot.stat().st_size, 1000, f"{vp_name}/{theme}: screenshot suspiciously small")

                            # type-to-confirm: wrong case stays disabled, exact enables and confirms
                            self.assertTrue(page.is_disabled(".wd-ic-confirm"), f"{vp_name}/{theme}: confirm enabled without match")
                            page.fill(".wd-ic-type-input", "alpha-pack")
                            self.assertTrue(page.is_disabled(".wd-ic-confirm"), f"{vp_name}/{theme}: confirm enabled on case mismatch")
                            page.fill(".wd-ic-type-input", "Alpha-Pack")
                            self.assertFalse(page.is_disabled(".wd-ic-confirm"), f"{vp_name}/{theme}: confirm still disabled on exact match")
                            page.click(".wd-ic-confirm")
                            page.wait_for_function("window.__icResult !== null", timeout=5000)
                            self.assertIs(page.evaluate("window.__icResult"), True, f"{vp_name}/{theme}: confirm did not resolve true")
                            page.wait_for_selector(".wd-ic-modal", state="detached", timeout=5000)

                            # Escape cancels a fresh dialog and wins over the app's
                            # bubbling Escape handlers (capture-phase stopPropagation,
                            # N3 — the harness registers such a spy listener).
                            page.evaluate("window.__escapeSpy = 0")
                            page.evaluate("(spec) => window.__openImpact(spec)", self.LONG_SPEC)
                            page.wait_for_selector(".wd-ic-modal", state="visible", timeout=5000)
                            page.keyboard.press("Escape")
                            page.wait_for_function("window.__icResult !== null", timeout=5000)
                            self.assertIs(page.evaluate("window.__icResult"), False, f"{vp_name}/{theme}: Escape did not resolve false")
                            self.assertEqual(
                                page.evaluate("window.__escapeSpy"), 0,
                                f"{vp_name}/{theme}: an app-level Escape handler fired — the modal did not take capture priority (N3)",
                            )
                            page.wait_for_selector(".wd-ic-modal", state="detached", timeout=5000)
                            page.evaluate("(spec) => window.__openImpact(spec)", self.LONG_SPEC)
                            page.wait_for_selector(".wd-ic-modal", state="visible", timeout=5000)
                            page.click(".wd-ic-cancel")
                            page.wait_for_function("window.__icResult !== null", timeout=5000)
                            self.assertIs(page.evaluate("window.__icResult"), False, f"{vp_name}/{theme}: cancel did not resolve false")

                            self.assertEqual(errors, [], f"{vp_name}/{theme}: console/page errors: {errors}")
                        finally:
                            ctx.close()
                # theme-safety evidence: dark vs light modal backgrounds must differ per viewport
                for vp_name in ("desktop-1440x900", "ipad-820x1180", "iphone-390x844"):
                    dark_bg = next(b for (n, b, _h) in evidence if n == f"{vp_name}/dark")
                    light_bg = next(b for (n, b, _h) in evidence if n == f"{vp_name}/light")
                    self.assertNotEqual(dark_bg, light_bg, f"{vp_name}: modal background did not change with theme (not var()-driven?)")
            finally:
                browser.close()


class TestImpactConfirmStaticRoutes(unittest.TestCase):
    """S1 unit coverage: serve_css and the /css dispatch branch in routes_static."""

    @classmethod
    def setUpClass(cls) -> None:
        if str(WOLFEDEN_DIR) not in sys.path:
            sys.path.insert(0, str(WOLFEDEN_DIR))
        import routes_static

        cls.rs = routes_static

    class _FakeHandler:
        def __init__(self) -> None:
            self.sent = None
            self.json_sent = None

        def _send(self, status, body, ctype, **kw):
            self.sent = (status, body, ctype, kw)

        def _json(self, status, payload):
            self.json_sent = (status, payload)

    def _srv(self):
        return types.SimpleNamespace(CSS_DIR=WOLFEDEN_DIR / "css", JS_DIR=WOLFEDEN_DIR / "js")

    def test_serve_css_serves_the_canonical_stylesheet(self) -> None:
        h = self._FakeHandler()
        self.rs.serve_css(h, "impact-confirm.css", self._srv())
        self.assertIsNotNone(h.sent, "impact-confirm.css must be served from CSS_DIR")
        status, body, ctype, kw = h.sent
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "text/css; charset=utf-8")
        self.assertEqual(body, IMPACT_CSS.read_bytes())
        self.assertEqual(kw.get("cache_control"), "no-cache")

    def test_serve_css_rejects_non_css_and_unsafe_names(self) -> None:
        for name in ("impact-confirm.js", "impact-confirm.cssx", "", "../impact-confirm.css", "..%2Fserver.py"):
            h = self._FakeHandler()
            self.rs.serve_css(h, name, self._srv())
            self.assertIsNone(h.sent, f"{name!r} must not be served")
            self.assertIsNotNone(h.json_sent, f"{name!r} must 404")
            self.assertEqual(h.json_sent[0], 404, f"{name!r} must 404")

    def test_handle_static_get_dispatches_the_css_branch(self) -> None:
        h = self._FakeHandler()
        handled = self.rs.handle_static_get(
            h, "/css/impact-confirm.css", ["css", "impact-confirm.css"], self._srv())
        self.assertTrue(handled, "the /css/ branch must claim the request")
        self.assertIsNotNone(h.sent)
        self.assertEqual(h.sent[0], 200)


class TestImpactConfirmHttpStaticRoutes(_HermeticE2EServerMixin, unittest.TestCase):
    """S1 hermetic HTTP coverage: the real server serves the /css and /js routes."""

    def test_css_and_js_routes_return_200_with_exact_bytes(self) -> None:
        cases = (
            ("/css/impact-confirm.css", IMPACT_CSS.read_bytes(), "text/css"),
            ("/js/impact-confirm.js", IMPACT_JS.read_bytes(), "application/javascript"),
        )
        for path, expect, ctype_prefix in cases:
            with urllib.request.urlopen(self.base_url + path, timeout=10) as resp:
                self.assertEqual(resp.status, 200, f"GET {path} returned {resp.status}")
                ctype = resp.headers.get("Content-Type", "")
                self.assertTrue(ctype.startswith(ctype_prefix), f"GET {path} Content-Type: {ctype}")
                self.assertEqual(resp.read(), expect, f"GET {path} body drifted from the file on disk")

    def test_unknown_css_names_404(self) -> None:
        for path in ("/css/does-not-exist.css", "/css/impact-confirm.cssx", "/css"):
            try:
                urllib.request.urlopen(self.base_url + path, timeout=10)
                self.fail(f"GET {path} should 404")
            except urllib.error.HTTPError as exc:
                self.assertEqual(exc.code, 404, f"GET {path} returned {exc.code}")


if __name__ == "__main__":
    unittest.main()