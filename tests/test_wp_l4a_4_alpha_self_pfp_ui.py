"""Hermetic tests for wp-l4a.4: Frontend Alpha Self-PFP Settings & Live Avatar Rendering.

Covers:
  * LF line endings & no UTF-8 BOM on new/edited assets and tests
  * `node --check` syntax validation on alpha-self-pfp.js and bridge-burst-groups.js
  * CSS theme-token-only contract (zero hardcoded hex/rgb/rgba/hsl colors, zero CDN URLs)
  * `routes_static.serve_js` & `serve_css` serve both new assets
  * `packages/wolfeden/index.html` thin <link>/<script>, #sec-alpha-self-pfp mount,
    guarded init({ getState }), refresh hook, and Council data-alpha-handle
  * Monolith Freeze guardrail (`--strict` and `--base main --strict`) and index.html net <= +30
  * Node behavioral tests (fake DOM + fake fetch):
      - Opt-in toggle default OFF + explicit Nano Banana shared plan quota notice
      - Toggle ON/OFF PATCH /api/alphas/avatar-config + 403 revert behavior
      - 3-word aesthetic chip add (Enter/comma), remove (button/Backspace), max-3 enforcement
      - Backend style_words sanitization parity (HTML/control chars/32-char cap)
      - Regenerate All POST /api/alphas/avatars/regenerate-all + busy state + summary
      - Per-Alpha Regenerate POST /api/alphas/<handle>/avatar/regenerate + error handling
      - XSS escaping in esc(), renderAvatarTooltipHtml(), and live tooltip DOM
      - wp-l4a.12: hover popover shows the role/persona description (never the
        image-generation prompt) beside an enlarged portrait
      - Live avatar rendering across sidebar, chat bubbles, Council, and Bridge burst cards
      - Graceful fallback to Emoji PFP when disabled, 404, or image onerror
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
MODULE_JS = WOLFEDEN_DIR / "js" / "alpha-self-pfp.js"
MODULE_CSS = WOLFEDEN_DIR / "css" / "alpha-self-pfp.css"
BRIDGE_JS = WOLFEDEN_DIR / "js" / "bridge-burst-groups.js"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


def _run_node(script: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not available on PATH")
    with tempfile.TemporaryDirectory(prefix="wd-aspfp-test-") as tmpdir:
        entry = pathlib.Path(tmpdir) / "runner.js"
        entry.write_bytes(script.replace("\r\n", "\n").encode("utf-8"))
        return subprocess.run(
            [node, str(entry)],
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
        )


def _make_fake_dom_preamble() -> str:
    return r"""
function makeClassList(el) {
  function list() {
    return (el._className || "").split(/\s+/).filter(Boolean);
  }
  function save(arr) {
    el._className = Array.from(new Set(arr)).join(" ");
  }
  return {
    add: function () {
      const s = list();
      for (let i = 0; i < arguments.length; i += 1) {
        if (arguments[i] && s.indexOf(arguments[i]) === -1) s.push(arguments[i]);
      }
      save(s);
    },
    remove: function () {
      let s = list();
      for (let i = 0; i < arguments.length; i += 1) {
        const idx = s.indexOf(arguments[i]);
        if (idx !== -1) s.splice(idx, 1);
      }
      save(s);
    },
    toggle: function (cls, force) {
      const has = list().indexOf(cls) !== -1;
      const want = force === undefined ? !has : Boolean(force);
      if (want) this.add(cls); else this.remove(cls);
      return want;
    },
    contains: function (cls) { return list().indexOf(cls) !== -1; },
  };
}

function matchesSimple(el, sel) {
  if (!el || el.nodeType !== 1) return false;
  sel = sel.trim();
  if (!sel) return false;
  // Support descendant combinator separated by spaces.
  const parts = sel.split(/\s+/);
  if (parts.length > 1) {
    if (!matchesSimple(el, parts[parts.length - 1])) return false;
    let cur = el.parentNode;
    for (let p = parts.length - 2; p >= 0; p -= 1) {
      let found = false;
      while (cur) {
        if (matchesSimple(cur, parts[p])) { found = true; cur = cur.parentNode; break; }
        cur = cur.parentNode;
      }
      if (!found) return false;
    }
    return true;
  }
  const token = sel;
  const tagMatch = token.match(/^[a-z0-9-]+/i);
  if (tagMatch && el.tagName.toLowerCase() !== tagMatch[0].toLowerCase()) return false;
  const idMatches = token.match(/#[a-z0-9_-]+/gi) || [];
  for (let i = 0; i < idMatches.length; i += 1) {
    if (el.id !== idMatches[i].slice(1)) return false;
  }
  const clsMatches = token.match(/\.[a-z0-9_-]+/gi) || [];
  for (let i = 0; i < clsMatches.length; i += 1) {
    if (!el.classList.contains(clsMatches[i].slice(1))) return false;
  }
  const attrRe = /\[([a-z0-9_-]+)(?:="([^"]*)")?\]/gi;
  let m;
  while ((m = attrRe.exec(token))) {
    const val = el.getAttribute(m[1]);
    if (m[2] !== undefined) {
      if (val !== m[2]) return false;
    } else if (val === null) {
      return false;
    }
  }
  return true;
}

function makeFakeElement(tag, doc) {
  const el = {
    nodeType: 1,
    tagName: String(tag || "div").toUpperCase(),
    ownerDocument: doc,
    parentNode: null,
    childNodes: [],
    _attrs: Object.create(null),
    _listeners: Object.create(null),
    _className: "",
    _text: "",
    _value: "",
    checked: false,
    disabled: false,
    style: {},
    type: "",
    placeholder: "",
    maxLength: 0,
    autocomplete: "",
    loading: "",
    alt: "",
    src: "",
    get id() { return this._attrs.id || ""; },
    set id(v) { this.setAttribute("id", String(v)); },
    get className() { return this._className; },
    set className(v) { this._className = String(v || ""); },
    get value() { return this._value; },
    set value(v) { this._value = String(v === undefined || v === null ? "" : v); },
    get textContent() {
      if (this.childNodes.length === 0) return this._text;
      return this.childNodes.map(function (c) { return c.textContent || ""; }).join("");
    },
    set textContent(v) {
      this.childNodes = [];
      this._text = String(v === undefined || v === null ? "" : v);
    },
    get innerHTML() { return this._innerHTML || ""; },
    set innerHTML(v) {
      if (v === "") { this.childNodes = []; this._text = ""; }
      this._innerHTML = String(v || "");
    },
    getAttribute: function (k) {
      const key = String(k).toLowerCase();
      if (key === "class") return this._className || null;
      return Object.prototype.hasOwnProperty.call(this._attrs, key) ? this._attrs[key] : null;
    },
    setAttribute: function (k, v) {
      const key = String(k).toLowerCase();
      const s = String(v);
      this._attrs[key] = s;
      if (key === "class") this._className = s;
      if (key === "src") this.src = s;
    },
    removeAttribute: function (k) {
      const key = String(k).toLowerCase();
      delete this._attrs[key];
      if (key === "class") this._className = "";
    },
    appendChild: function (child) {
      if (child.parentNode) child.parentNode.removeChild(child);
      child.parentNode = this;
      this.childNodes.push(child);
      return child;
    },
    removeChild: function (child) {
      const idx = this.childNodes.indexOf(child);
      if (idx !== -1) this.childNodes.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    addEventListener: function (ev, fn) {
      if (!this._listeners[ev]) this._listeners[ev] = [];
      this._listeners[ev].push(fn);
    },
    removeEventListener: function (ev, fn) {
      if (!this._listeners[ev]) return;
      this._listeners[ev] = this._listeners[ev].filter(function (f) { return f !== fn; });
    },
    dispatchEvent: function (ev) {
      const list = this._listeners[ev.type] || [];
      ev.target = ev.target || this;
      ev.preventDefault = ev.preventDefault || function () {};
      ev.stopPropagation = ev.stopPropagation || function () {};
      for (let i = 0; i < list.length; i += 1) list[i].call(this, ev);
    },
    click: function () { this.dispatchEvent({ type: "click" }); },
    focus: function () { doc.activeElement = this; },
    getBoundingClientRect: function () { return { top: 20, left: 40, bottom: 52, right: 72, width: 32, height: 32 }; },
    matches: function (selList) {
      const parts = String(selList).split(",");
      for (let i = 0; i < parts.length; i += 1) {
        if (matchesSimple(this, parts[i])) return true;
      }
      return false;
    },
    closest: function (selList) {
      let cur = this;
      while (cur && cur.nodeType === 1) {
        if (cur.matches(selList)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
    querySelectorAll: function (selList) {
      const out = [];
      const self = this;
      function walk(node) {
        for (let i = 0; i < node.childNodes.length; i += 1) {
          const ch = node.childNodes[i];
          if (ch.nodeType === 1 && ch.matches(selList)) out.push(ch);
          walk(ch);
        }
      }
      walk(self);
      return out;
    },
    querySelector: function (selList) {
      const all = this.querySelectorAll(selList);
      return all.length ? all[0] : null;
    },
  };
  el.classList = makeClassList(el);
  return el;
}

function makeFakeDocument() {
  const listeners = Object.create(null);
  const doc = {
    activeElement: null,
    createElement: function (tag) { return makeFakeElement(tag, doc); },
    getElementById: function (id) { return doc.body.querySelector("#" + id); },
    querySelector: function (sel) { return doc.body.querySelector(sel); },
    querySelectorAll: function (sel) { return doc.body.querySelectorAll(sel); },
    addEventListener: function (ev, fn) {
      if (!listeners[ev]) listeners[ev] = [];
      listeners[ev].push(fn);
    },
    removeEventListener: function (ev, fn) {
      if (!listeners[ev]) return;
      listeners[ev] = listeners[ev].filter(function (f) { return f !== fn; });
    },
    dispatchEvent: function (ev) {
      const list = listeners[ev.type] || [];
      ev.preventDefault = ev.preventDefault || function () {};
      ev.stopPropagation = ev.stopPropagation || function () {};
      for (let i = 0; i < list.length; i += 1) list[i].call(doc, ev);
    },
  };
  doc.body = makeFakeElement("body", doc);
  return doc;
}

function makeJsonResp(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status: status,
    json: function () { return Promise.resolve(body); },
  };
}

function flushPromises() {
  return new Promise(function (resolve) { setTimeout(resolve, 25); });
}
"""


class AlphaSelfPfpStaticContractTests(unittest.TestCase):
    def test_files_exist_lf_and_no_bom(self):
        for path in (MODULE_JS, MODULE_CSS, BRIDGE_JS, INDEX_HTML, pathlib.Path(__file__).resolve()):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {path}")

    def test_node_check_syntax(self):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node not available on PATH")
        for path in (MODULE_JS, BRIDGE_JS):
            proc = subprocess.run(
                [node, "--check", str(path)],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, f"{path}: {proc.stderr or proc.stdout}")

    def test_css_theme_tokens_only_no_hardcoded_colors_or_cdn(self):
        css = MODULE_CSS.read_text(encoding="utf-8")
        stripped = _strip_css_comments(css)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", stripped), "Hardcoded hex color in CSS")
        self.assertIsNone(re.search(r"\brgba?\s*\(", stripped, re.I), "Hardcoded rgb/rgba color in CSS")
        self.assertIsNone(re.search(r"\bhsla?\s*\(", stripped, re.I), "Hardcoded hsl/hsla color in CSS")
        self.assertNotIn("http://", stripped)
        self.assertNotIn("https://", stripped)
        self.assertIn("var(--", stripped)
        self.assertIn("@media (max-width: 640px)", stripped)

        js = MODULE_JS.read_text(encoding="utf-8")
        self.assertNotIn("cdn.", js.lower())
        self.assertNotIn("https://", js)

    def test_index_html_thin_wiring(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/alpha-self-pfp.css">', html)
        self.assertIn('<script src="/js/alpha-self-pfp.js"></script>', html)
        self.assertIn('id="sec-alpha-self-pfp"', html)
        self.assertIn("WolfeDenAlphaSelfPfp.init({ getState:", html)
        self.assertIn("WolfeDenAlphaSelfPfp.refresh(data.alphas)", html)
        self.assertIn('data-alpha-handle="', html)

    def test_routes_static_serves_js_and_css(self):
        wd_str = str(WOLFEDEN_DIR)
        if wd_str not in sys.path:
            sys.path.insert(0, wd_str)
        import routes_static  # noqa: PLC0415

        captured: list[tuple[int, bytes, str, str]] = []

        class FakeHandler:
            def _send(self, status, body, ctype, cache_control=""):
                captured.append((status, body, ctype, cache_control))

            def _json(self, status, data):
                captured.append((status, str(data).encode("utf-8"), "application/json", ""))

        srv = types.SimpleNamespace(
            JS_DIR=WOLFEDEN_DIR / "js",
            CSS_DIR=WOLFEDEN_DIR / "css",
        )
        handler = FakeHandler()
        routes_static.serve_js(handler, "alpha-self-pfp.js", srv)
        routes_static.serve_css(handler, "alpha-self-pfp.css", srv)
        self.assertEqual(len(captured), 2)
        self.assertEqual(captured[0][0], 200)
        self.assertIn("javascript", captured[0][2])
        self.assertIn(b"WolfeDenAlphaSelfPfp", captured[0][1])
        self.assertEqual(captured[1][0], 200)
        self.assertIn("text/css", captured[1][2])
        self.assertIn(b".aspfp-gallery", captured[1][1])

    def test_monolith_freeze_strict_and_base_main_pass(self):
        for args in (("--strict",), ("--base", "main", "--strict")):
            proc = subprocess.run(
                [sys.executable, str(FREEZE_SCRIPT), *args],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

        diff = subprocess.run(
            ["git", "diff", "--numstat", "main", "--", "packages/wolfeden/index.html"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(diff.returncode, 0)
        line = diff.stdout.strip()
        if line:
            added_s, removed_s, _ = line.split("\t", 2)
            net = int(added_s) - int(removed_s)
            self.assertLessEqual(net, 30, f"index.html net +{net} exceeds +30 target")


class AlphaSelfPfpNodeBehaviorTests(unittest.TestCase):
    def test_toggle_quota_notice_and_revert_on_403(self):
        script = _make_fake_dom_preamble() + f"""
const assert = require("assert");
const mod = require({str(MODULE_JS)!r});

(async function () {{
  const doc = makeFakeDocument();
  const mount = doc.createElement("div");
  mount.id = "sec-alpha-self-pfp";
  doc.body.appendChild(mount);

  const calls = [];
  let failNextPatch = false;
  const fakeFetch = function (url, opts) {{
    calls.push({{ url: url, method: (opts && opts.method) || "GET", body: opts && opts.body }});
    if (url === "/api/alphas/avatar-config" && (!opts || opts.method === "GET")) {{
      return Promise.resolve(makeJsonResp(200, {{
        ok: true,
        config: {{ alpha_auto_pfp_enabled: false, style_words: [], max_concurrent: 2, min_interval_sec: 15, size: 512 }},
      }}));
    }}
    if (url === "/api/alphas/avatar-config" && opts && opts.method === "PATCH") {{
      if (failNextPatch) {{
        return Promise.resolve(makeJsonResp(403, {{ ok: false, error: "Avatar config is read-only in demo mode" }}));
      }}
      const parsed = JSON.parse(opts.body);
      return Promise.resolve(makeJsonResp(200, {{
        ok: true,
        config: {{ alpha_auto_pfp_enabled: parsed.alpha_auto_pfp_enabled, style_words: parsed.style_words || [], max_concurrent: 2, min_interval_sec: 15, size: 512 }},
      }}));
    }}
    if (url.endsWith("/avatar?meta=1")) {{
      return Promise.resolve(makeJsonResp(404, {{ ok: false, code: "avatar_not_generated" }}));
    }}
    return Promise.resolve(makeJsonResp(404, {{ ok: false }}));
  }};

  mod.reset();
  mod.init({{
    doc: doc,
    win: {{ innerWidth: 1280 }},
    fetchImpl: fakeFetch,
    getState: function () {{ return {{ alphas: [{{ handle: "wolfe", name: "Wolfe", emoji: "🐺", role: "Alpha" }}], sessions: [] }}; }},
  }});
  await flushPromises();

  // Default OFF + explicit quota notice + Regenerate All disabled
  const notice = doc.getElementById("aspfpQuotaNotice");
  assert(notice, "quota notice should render");
  assert(/Nano Banana/i.test(notice.textContent));
  assert(/Antigravity plan quota/i.test(notice.textContent));
  assert.strictEqual(doc.getElementById("aspfpToggle").checked, false);
  assert.strictEqual(doc.getElementById("aspfpRegenAllBtn").disabled, true);

  // Toggle ON -> exact PATCH payload
  const toggle = doc.getElementById("aspfpToggle");
  toggle.checked = true;
  toggle.dispatchEvent({{ type: "change" }});
  await flushPromises();
  const patchCall = calls.find(function (c) {{ return c.method === "PATCH"; }});
  assert(patchCall, "expected PATCH /api/alphas/avatar-config");
  assert.strictEqual(patchCall.url, "/api/alphas/avatar-config");
  assert.deepStrictEqual(JSON.parse(patchCall.body), {{ alpha_auto_pfp_enabled: true }});
  assert.strictEqual(mod.getConfig().alpha_auto_pfp_enabled, true);
  assert.strictEqual(doc.getElementById("aspfpRegenAllBtn").disabled, false);

  // Failed PATCH (403 demo mode) reverts toggle and surfaces error
  failNextPatch = true;
  const toggle2 = doc.getElementById("aspfpToggle");
  toggle2.checked = false;
  toggle2.dispatchEvent({{ type: "change" }});
  await flushPromises();
  assert.strictEqual(mod.getConfig().alpha_auto_pfp_enabled, true);
  assert.strictEqual(doc.getElementById("aspfpToggle").checked, true);
  assert(/demo mode/i.test(doc.getElementById("aspfpStatus").textContent));
  mod.reset();
}})().catch(function (err) {{ console.error(err); process.exit(1); }});
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_style_word_chips_add_remove_backspace_and_max_three(self):
        script = _make_fake_dom_preamble() + f"""
const assert = require("assert");
const mod = require({str(MODULE_JS)!r});

(async function () {{
  assert.strictEqual(mod.sanitizeStyleWord("<b>Warm!</b>\\nGlow"), "warm glow");
  assert.strictEqual(mod.sanitizeStyleWord("a".repeat(50)).length, 32);
  const overflow = mod.mergeStyleInput(["minimal", "warm", "ink"], "noir");
  assert.deepStrictEqual(overflow.words, ["minimal", "warm", "ink"]);
  assert(/Up to 3/i.test(overflow.error));

  const doc = makeFakeDocument();
  const mount = doc.createElement("div");
  mount.id = "sec-alpha-self-pfp";
  doc.body.appendChild(mount);

  let serverStyle = [];
  const patches = [];
  const fakeFetch = function (url, opts) {{
    if (url === "/api/alphas/avatar-config" && opts && opts.method === "PATCH") {{
      const body = JSON.parse(opts.body);
      patches.push(body);
      if (body.style_words) serverStyle = body.style_words;
      return Promise.resolve(makeJsonResp(200, {{
        ok: true,
        config: {{ alpha_auto_pfp_enabled: false, style_words: serverStyle, max_concurrent: 2, min_interval_sec: 15, size: 512 }},
      }}));
    }}
    return Promise.resolve(makeJsonResp(200, {{ ok: true, config: {{ alpha_auto_pfp_enabled: false, style_words: serverStyle, max_concurrent: 2 }} }}));
  }};

  mod.reset();
  mod.init({{ doc: doc, win: {{}}, fetchImpl: fakeFetch, getState: function () {{ return {{ alphas: [] }}; }}, skipFetch: true }});

  // Add via Enter with comma-separated pair
  const input = doc.getElementById("aspfpStyleInput");
  input.value = "Painterly, Warm";
  input.dispatchEvent({{ type: "keydown", key: "Enter" }});
  await flushPromises();
  assert.deepStrictEqual(patches[0], {{ style_words: ["painterly", "warm"] }});
  assert.strictEqual(doc.getElementById("aspfpStyleCount").textContent, "2 / 3 words");

  // Add 3rd word -> input disabled at max 3
  const input2 = doc.getElementById("aspfpStyleInput");
  input2.value = "Editorial";
  input2.dispatchEvent({{ type: "keydown", key: "Enter" }});
  await flushPromises();
  assert.deepStrictEqual(patches[1], {{ style_words: ["painterly", "warm", "editorial"] }});
  assert.strictEqual(doc.getElementById("aspfpStyleCount").textContent, "3 / 3 words");
  assert.strictEqual(doc.getElementById("aspfpStyleInput").disabled, true);

  // Remove middle chip via × button
  const rmBtn = doc.querySelector('[data-aspfp-remove-word="warm"]');
  assert(rmBtn, "remove button should exist");
  rmBtn.click();
  await flushPromises();
  assert.deepStrictEqual(patches[2], {{ style_words: ["painterly", "editorial"] }});

  // Backspace on empty input removes last chip
  const input3 = doc.getElementById("aspfpStyleInput");
  input3.value = "";
  input3.dispatchEvent({{ type: "keydown", key: "Backspace" }});
  await flushPromises();
  assert.deepStrictEqual(patches[3], {{ style_words: ["painterly"] }});
  mod.reset();
}})().catch(function (err) {{ console.error(err); process.exit(1); }});
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_regenerate_all_and_single_routes_and_errors(self):
        script = _make_fake_dom_preamble() + f"""
const assert = require("assert");
const mod = require({str(MODULE_JS)!r});

(async function () {{
  const doc = makeFakeDocument();
  const mount = doc.createElement("div");
  mount.id = "sec-alpha-self-pfp";
  doc.body.appendChild(mount);

  const calls = [];
  let failSingle = false;
  const fakeFetch = function (url, opts) {{
    const method = (opts && opts.method) || "GET";
    calls.push({{ url: url, method: method, body: opts && opts.body }});
    if (url === "/api/alphas/avatars/regenerate-all" && method === "POST") {{
      return Promise.resolve(makeJsonResp(200, {{
        ok: true,
        enabled: true,
        generated: [{{ handle: "wolfe", meta: {{ handle: "wolfe", prompt: "Lead wolf portrait", generated_at: "2026-12-28T00:00:00Z" }} }}],
        skipped: [{{ handle: "sara", reason: "cached" }}],
        errors: [],
        batch: 2,
        remaining: 0,
      }}));
    }}
    if (url === "/api/alphas/torin/avatar/regenerate" && method === "POST") {{
      if (failSingle) {{
        return Promise.resolve(makeJsonResp(400, {{ ok: false, code: "openrouter_image_gen_forbidden", error: "OpenRouter forbidden" }}));
      }}
      return Promise.resolve(makeJsonResp(200, {{
        ok: true,
        handle: "torin",
        meta: {{ handle: "torin", prompt: "Calm strategist owl", generated_at: "2026-12-28T00:01:00Z" }},
      }}));
    }}
    return Promise.resolve(makeJsonResp(404, {{ ok: false }}));
  }};

  mod.reset();
  mod.init({{
    doc: doc,
    win: {{}},
    fetchImpl: fakeFetch,
    config: {{ alpha_auto_pfp_enabled: true, style_words: ["warm"], max_concurrent: 2 }},
    alphas: [
      {{ handle: "wolfe", name: "Wolfe", emoji: "🐺" }},
      {{ handle: "torin", name: "Torin", emoji: "🦉" }},
      {{ handle: "sara", name: "Sara", emoji: "🦊" }},
    ],
    skipFetch: true,
  }});

  doc.getElementById("aspfpRegenAllBtn").click();
  await flushPromises();
  const allCall = calls.find(function (c) {{ return c.url === "/api/alphas/avatars/regenerate-all"; }});
  assert(allCall, "expected POST /api/alphas/avatars/regenerate-all");
  assert.strictEqual(allCall.method, "POST");
  // wp-l4a.10 made "Regenerate All" a true force-regenerate; the payload now
  // carries the new fields (expectation aligned with the shipped module).
  assert.deepStrictEqual(JSON.parse(allCall.body), {{ max_batch: 2, force: true, only_stale_style: false, skip_handles: [] }});
  assert(/Generated 1/.test(doc.getElementById("aspfpStatus").textContent));
  assert.strictEqual(mod.hasAvailableAvatar("wolfe"), true);

  // Per-Alpha regenerate success
  doc.querySelector('[data-aspfp-regen="torin"]').click();
  await flushPromises();
  const oneCall = calls.find(function (c) {{ return c.url === "/api/alphas/torin/avatar/regenerate"; }});
  assert(oneCall, "expected POST /api/alphas/torin/avatar/regenerate");
  assert.strictEqual(oneCall.method, "POST");
  assert.strictEqual(mod.hasAvailableAvatar("torin"), true);
  // wp-l4a.12: the description is the agent's role/persona text, never the
  // image-generation prompt (meta.prompt) returned by the regenerate routes.
  const torinDesc = mod.getSelfDescription("torin");
  assert.strictEqual(torinDesc, "WolfePack Alpha");
  assert(!/Calm strategist owl/.test(torinDesc), "meta.prompt must never become the self-description");
  assert(!/Lead wolf portrait/.test(mod.getSelfDescription("wolfe")), "meta.prompt must never become the self-description");

  // Per-Alpha regenerate failure surfaces server message
  failSingle = true;
  doc.querySelector('[data-aspfp-regen="torin"]').click();
  await flushPromises();
  assert(/OpenRouter forbidden/i.test(doc.getElementById("aspfpStatus").textContent));
  mod.reset();
}})().catch(function (err) {{ console.error(err); process.exit(1); }});
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_live_avatars_fallback_and_xss_safe_tooltip(self):
        script = _make_fake_dom_preamble() + f"""
const assert = require("assert");
const mod = require({str(MODULE_JS)!r});

(async function () {{
  const payload = '<img src=x onerror="alert(1)"> & "quoted"';
  const escapedHtml = mod.renderAvatarTooltipHtml("wolfe", payload);
  assert(!escapedHtml.includes("<img"), "tooltip HTML must escape tags");
  assert(escapedHtml.includes("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;"));

  const doc = makeFakeDocument();
  const sidebarAvatar = doc.createElement("span");
  sidebarAvatar.className = "epfp-avatar epfp-sidebar-avatar is-emoji";
  sidebarAvatar.setAttribute("data-epfp-handle", "wolfe");
  sidebarAvatar.setAttribute("title", "Wolfe");
  sidebarAvatar.textContent = "🐺";
  doc.body.appendChild(sidebarAvatar);

  const chatAvatar = doc.createElement("button");
  chatAvatar.className = "epfp-avatar msg-avatar is-emoji";
  chatAvatar.setAttribute("data-epfp-handle", "missing_alpha");
  chatAvatar.setAttribute("title", "Change emoji avatar for Missing");
  chatAvatar.textContent = "🦊";
  doc.body.appendChild(chatAvatar);

  const councilAvatar = doc.createElement("span");
  councilAvatar.className = "council-avatar";
  councilAvatar.setAttribute("data-alpha-handle", "wolfe");
  councilAvatar.textContent = "W";
  doc.body.appendChild(councilAvatar);

  const burst = doc.createElement("div");
  burst.className = "bbg-burst";
  burst.setAttribute("data-bbg-sender", "handle:wolfe");
  const burstAvatar = doc.createElement("span");
  burstAvatar.className = "bbg-burst-avatar";
  burstAvatar.setAttribute("data-alpha-handle", "wolfe");
  burstAvatar.textContent = "W";
  burst.appendChild(burstAvatar);
  doc.body.appendChild(burst);

  let metaCalls = 0;
  const fakeFetch = function (url) {{
    if (url === "/api/alphas/wolfe/avatar?meta=1") {{
      return Promise.resolve(makeJsonResp(200, {{
        ok: true,
        handle: "wolfe",
        meta: {{ handle: "wolfe", prompt: payload }},
      }}));
    }}
    if (url === "/api/alphas/missing_alpha/avatar?meta=1") {{
      metaCalls += 1;
      return Promise.resolve(makeJsonResp(404, {{ ok: false, code: "avatar_not_generated" }}));
    }}
    return Promise.resolve(makeJsonResp(404, {{ ok: false }}));
  }};

  // Disabled -> untouched Emoji PFPs, zero meta fetches
  mod.reset();
  mod.init({{
    doc: doc,
    win: {{ innerWidth: 1280 }},
    fetchImpl: fakeFetch,
    config: {{ alpha_auto_pfp_enabled: false, style_words: [] }},
    alphas: [{{ handle: "wolfe", name: "Wolfe", emoji: "🐺" }}],
    skipFetch: true,
  }});
  mod.applyLiveAvatars(doc);
  assert.strictEqual(sidebarAvatar.querySelector(".aspfp-img"), null);
  assert.strictEqual(councilAvatar.querySelector(".aspfp-img"), null);
  assert.strictEqual(metaCalls, 0);

  // Enabled -> overlays WebP images for wolfe across sidebar, council, bridge burst;
  // missing_alpha stays on Emoji PFP and 404 is memoized.
  mod.reset();
  mod.init({{
    doc: doc,
    win: {{ innerWidth: 1280 }},
    fetchImpl: fakeFetch,
    config: {{ alpha_auto_pfp_enabled: true, style_words: [] }},
    alphas: [{{ handle: "wolfe", name: "Wolfe", emoji: "🐺" }}],
    skipFetch: true,
  }});
  mod.applyLiveAvatars(doc);
  await flushPromises();
  mod.applyLiveAvatars(doc);
  assert.strictEqual(metaCalls, 1, "404 metadata should be memoized");
  assert(sidebarAvatar.classList.contains("has-aspfp-img"));
  assert(sidebarAvatar.querySelector(".aspfp-img").getAttribute("src").startsWith("/api/alphas/wolfe/avatar"));
  assert(councilAvatar.classList.contains("has-aspfp-img"));
  assert(burstAvatar.classList.contains("has-aspfp-img"));
  assert.strictEqual(chatAvatar.querySelector(".aspfp-img"), null);
  assert.strictEqual(chatAvatar.textContent, "🦊");

  // Accessible hover popover (wp-l4a.12): side-by-side enlarged portrait + role
  // description; the image-generation prompt (payload) must never appear, and user
  // text is only ever set via textContent (no injected DOM nodes).
  doc.dispatchEvent({{ type: "mouseenter", target: sidebarAvatar }});
  const tip = doc.getElementById("aspfpTooltip");
  assert(tip && tip.classList.contains("is-open"));
  assert(tip.querySelector(".aspfp-tooltip-media"), "popover needs the portrait media column");
  const tipImg = tip.querySelector(".aspfp-tooltip-img");
  assert(tipImg, "enlarged portrait <img> when a live avatar exists");
  assert(tipImg.getAttribute("src").startsWith("/api/alphas/wolfe/avatar"));
  assert.strictEqual(tipImg.getAttribute("alt"), "Wolfe portrait");
  assert(tip.querySelector(".aspfp-tooltip-content"), "popover needs the content column");
  assert(tip.textContent.includes("Wolfe"));
  assert(!tip.textContent.includes(payload), "meta.prompt must never render in the tooltip");
  assert(!tip.textContent.includes("<img"), "user text must never become markup");
  doc.dispatchEvent({{ type: "keydown", key: "Escape" }});
  assert(!tip.classList.contains("is-open"));

  // Image onerror -> removes <img> and restores Emoji PFP fallback cleanly
  const img = sidebarAvatar.querySelector(".aspfp-img");
  img.dispatchEvent({{ type: "error" }});
  assert.strictEqual(sidebarAvatar.querySelector(".aspfp-img"), null);
  assert(!sidebarAvatar.classList.contains("has-aspfp-img"));
  assert.strictEqual(mod.hasAvailableAvatar("wolfe"), false);

  // Toggle OFF -> removes stale overlay + clears injected title on nodes that had none,
  // and restores original title on nodes that did (Juniper review fix).
  // wp-l4a.12: the injected title carries the role description, never meta.prompt.
  assert.strictEqual(councilAvatar.getAttribute("data-aspfp-orig-title"), "");
  assert(!councilAvatar.getAttribute("title").includes(payload), "injected title must never carry the image-generation prompt");
  assert(councilAvatar.getAttribute("title").includes("WolfePack Alpha"));
  mod.init({{
    doc: doc,
    win: {{ innerWidth: 1280 }},
    fetchImpl: fakeFetch,
    config: {{ alpha_auto_pfp_enabled: false, style_words: [] }},
    alphas: [{{ handle: "wolfe", name: "Wolfe", emoji: "🐺" }}],
    skipFetch: true,
  }});
  mod.applyLiveAvatars(doc);
  assert.strictEqual(councilAvatar.querySelector(".aspfp-img"), null);
  assert.strictEqual(councilAvatar.getAttribute("title"), null, "toggle OFF must clear injected title when node had none");
  assert.strictEqual(sidebarAvatar.getAttribute("title"), "Wolfe", "toggle OFF must restore original title");
  mod.reset();
}})().catch(function (err) {{ console.error(err); process.exit(1); }});
"""
        proc = _run_node(script)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
