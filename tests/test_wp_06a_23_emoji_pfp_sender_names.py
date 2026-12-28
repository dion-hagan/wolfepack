"""Hermetic tests for wp-06a.23: Emoji PFPs & True Sender Names.

Covers:
  * LF line endings & no UTF-8 BOM on new/edited files
  * `node --check` syntax validation on packages/wolfeden/js/emoji-pfp-picker.js
  * CSS theme-token-only contract (zero hardcoded hex/rgb/rgba/hsl colors)
  * Monolith Freeze guardrail (`python scripts/check-monolith-freeze.py --strict`)
  * `packages/wolfeden/index.html` thin <link>/<script> & guarded delegation wiring
  * Static HTTP asset serving via `routes_static.serve_js` & `serve_css` (no live server)
  * Node unit tests:
      - Animal-first category ordering & catalog ordering
      - Keyword search ("fox", "wolf", "rocket", "poodle") + empty/no-match cases
      - "Let agent pick" mode (`AUTO_PICK_VALUE`, `isAutoPick`, `pickRandomAnimalEmoji`)
      - Emoji avatar rendering vs single-letter initial fallback (editable & static)
      - True sender name resolution (Sara/Torin/Sable/Juniper; NEVER Neon/Claude/Gemini/
        antigravity-pro/local-basalt/codex-gpt)
      - XSS escaping on all user/agent labels, attributes, and malicious emoji inputs
      - Persistence: localStorage save/load/clear + best-effort alpha rename POST
      - Fake-DOM tests for `renderAssistantRoleHtml`, `syncHeaderAvatar`,
        `enhanceTeamDenAvatars`, `openPicker` (animals first, search, auto-pick),
        and `mountNewAgentPicker`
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
PICKER_JS = WOLFEDEN_DIR / "js" / "emoji-pfp-picker.js"
PICKER_CSS = WOLFEDEN_DIR / "css" / "emoji-pfp-picker.css"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
FREEZE_SCRIPT = ROOT / "scripts" / "check-monolith-freeze.py"


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)


def _run_node(script: str, *extra_args: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node not available on PATH")
    with tempfile.TemporaryDirectory(prefix="wd-epfp-test-") as tmpdir:
        entry = pathlib.Path(tmpdir) / "runner.js"
        entry.write_bytes(script.replace("\r\n", "\n").encode("utf-8"))
        return subprocess.run(
            [node, str(entry), *extra_args],
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
        )


class EmojiPfpStaticContractTests(unittest.TestCase):
    def test_files_exist_lf_and_no_bom(self):
        for path in (PICKER_JS, PICKER_CSS, INDEX_HTML, pathlib.Path(__file__).resolve()):
            raw = path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path}")
            self.assertNotIn(b"\r\n", raw, f"CRLF found in {path}")

    def test_node_check_syntax(self):
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node not available on PATH")
        proc = subprocess.run(
            [node, "--check", str(PICKER_JS)],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_css_theme_tokens_only_no_hardcoded_colors(self):
        css = PICKER_CSS.read_text(encoding="utf-8")
        stripped = _strip_css_comments(css)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", stripped), "Hardcoded hex color in CSS")
        self.assertIsNone(re.search(r"\brgba?\s*\(", stripped, re.I), "Hardcoded rgb/rgba color in CSS")
        self.assertIsNone(re.search(r"\bhsla?\s*\(", stripped, re.I), "Hardcoded hsl/hsla color in CSS")
        self.assertIn("var(--", stripped)
        self.assertIn("@media (max-width: 640px)", stripped)

    def test_index_html_links_extracted_assets_only(self):
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertIn('<link rel="stylesheet" href="/css/emoji-pfp-picker.css">', html)
        self.assertIn('<script src="/js/emoji-pfp-picker.js"></script>', html)
        self.assertIn("WolfeDenEmojiPfp.renderAssistantRoleHtml", html)
        self.assertIn("WolfeDenEmojiPfp.syncHeaderAvatar", html)
        self.assertIn("WolfeDenEmojiPfp.renderSidebarAvatarHtml", html)
        self.assertIn("WolfeDenEmojiPfp.renderUserAvatarHtml", html)
        self.assertIn("WolfeDenEmojiPfp.recordLaunchedAgentEmoji", html)
        self.assertIn("WolfeDenEmojiPfp.init({ getState:", html)

    def test_monolith_freeze_strict_passes(self):
        for args in (("--strict",), ("--base", "main", "--strict")):
            proc = subprocess.run(
                [sys.executable, str(FREEZE_SCRIPT), *args],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, f"{args}: {proc.stdout}\n{proc.stderr}")
            self.assertIn("0 violation(s)", proc.stdout, f"{args}: {proc.stdout}")

    def test_routes_static_serves_js_and_css(self):
        sys.path.insert(0, str(WOLFEDEN_DIR))
        try:
            import routes_static
        finally:
            if str(WOLFEDEN_DIR) in sys.path:
                sys.path.remove(str(WOLFEDEN_DIR))

        class _FakeHandler:
            def __init__(self):
                self.status = None
                self.headers = {}
                self.body = b""

            def _send(self, code, body, content_type, cache_control=""):
                self.status = code
                self.body = body
                self.headers["content-type"] = content_type
                self.headers["cache-control"] = cache_control

            def _json(self, code, payload):
                self.status = code
                self.body = str(payload).encode("utf-8")
                self.headers["content-type"] = "application/json"

        srv = types.SimpleNamespace(
            JS_DIR=WOLFEDEN_DIR / "js",
            CSS_DIR=WOLFEDEN_DIR / "css",
        )

        js_handler = _FakeHandler()
        routes_static.serve_js(js_handler, "emoji-pfp-picker.js", srv)
        self.assertEqual(js_handler.status, 200)
        self.assertIn("javascript", js_handler.headers.get("content-type", "").lower())
        self.assertIn(b"WolfeDenEmojiPfp", js_handler.body)

        css_handler = _FakeHandler()
        routes_static.serve_css(css_handler, "emoji-pfp-picker.css", srv)
        self.assertEqual(css_handler.status, 200)
        self.assertIn("text/css", css_handler.headers.get("content-type", "").lower())
        self.assertIn(b".epfp-popover", css_handler.body)


class EmojiPfpNodeBehaviorTests(unittest.TestCase):
    def test_catalog_search_and_auto_pick(self):
        script = r"""
const assert = require("assert");
const mod = require(process.argv[2]);

// Animals category strictly first
const cats = mod.getCategories();
assert.strictEqual(cats[0].id, "animals", "Animals category must be first");
assert.ok(cats.length >= 6, "Expected full category list");

const catalog = mod.getCatalog();
assert.strictEqual(catalog[0].category, "animals", "Catalog must start with animals");

// Keyword search
const fox = mod.searchEmojis("fox");
assert.ok(fox.some(e => e.emoji === "🦊"), "fox search should include fox emoji");
const wolf = mod.searchEmojis("wolf");
assert.ok(wolf.some(e => e.emoji === "🐺"), "wolf search should include wolf emoji");
const rocket = mod.searchEmojis("rocket");
assert.ok(rocket.some(e => e.emoji === "🚀"), "rocket search should include rocket emoji");
const poodle = mod.searchEmojis("poodle");
assert.ok(poodle.some(e => e.emoji === "🐩"), "poodle search should include poodle emoji");

// Empty query filters to requested category (default animals)
const defaultList = mod.searchEmojis("");
assert.ok(defaultList.length > 10);
assert.ok(defaultList.every(e => e.category === "animals"));

// No match
assert.deepStrictEqual(mod.searchEmojis("zzznomatchxyz"), []);

// Let agent pick mode
assert.strictEqual(mod.AUTO_PICK_VALUE, "auto");
assert.strictEqual(mod.isAutoPick("auto"), true);
assert.strictEqual(mod.isAutoPick("AUTO"), true);
assert.strictEqual(mod.isAutoPick("🐺"), false);
const picked = mod.pickRandomAnimalEmoji("juniper");
assert.ok(defaultList.some(e => e.emoji === picked), "pickRandomAnimalEmoji should pick from animals");
console.log("OK");
"""
        proc = _run_node(script, str(PICKER_JS))
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_true_sender_names_never_model_names(self):
        script = r"""
const assert = require("assert");
const mod = require(process.argv[2]);

const alphas = [
  { handle: "sara", name: "Sara", emoji: "🦊", thread_id: "t-sara" },
  { handle: "torin", name: "Torin", emoji: "🐺", thread_id: "t-torin" },
  { handle: "sable", name: "Sable", emoji: "🦉", thread_id: "t-sable" },
];

const FORBIDDEN = [
  "neon", "claude", "gemini", "antigravity-pro", "local-basalt", "codex-gpt",
  "claude-opus", "claude-sonnet", "gemini 4 neon", "deepseek", "qwen",
];

// Alpha lookup by thread_id even when item.sender says "Neon"
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { sender: "Neon", model: "antigravity-pro" },
    meta: { id: "t-sara", label: "Sara — Den Lead" },
    alphas,
  }),
  "Sara"
);

// Alpha lookup by handle
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { sender: "Claude", sender_meta: { handle: "torin", name: "Claude Opus" } },
    meta: { id: "t-other" },
    alphas,
  }),
  "Torin"
);

// Prefix name for Sable
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { sender: "codex-gpt", model: "codex-gpt" },
    meta: { id: "t-sable" },
    alphas,
  }),
  "Sable"
);

// Pup prefix name Juniper (not in alphas roster!)
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { model: "local-basalt" },
    meta: { id: "t-pup-1", display_title: "Juniper · wp-06a.23", role: "pup" },
    alphas,
  }),
  "Juniper"
);

// Leading emoji + prefix name
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { model: "Gemini 4 Neon · Orchestrator" },
    meta: { id: "t-pup-2", title: "🐩 Juniper: emoji picker", role: "pup" },
    alphas,
  }),
  "Juniper"
);

// Pure model-only metadata MUST fall back to role/Agent, NEVER model name
for (const bad of FORBIDDEN) {
  assert.strictEqual(mod.isModelName(bad), true, "Expected isModelName(" + bad + ") === true");
  const resolved = mod.resolveTrueSenderName({
    item: { sender: bad, model: bad, sender_meta: { name: bad } },
    meta: { id: "t-x", label: bad, role: "pup" },
    alphas: [],
  });
  assert.strictEqual(mod.isModelName(resolved), false, "Resolved sender leaked model name: " + resolved);
  assert.notStrictEqual(resolved.toLowerCase(), bad.toLowerCase());
}

console.log("OK");
"""
        proc = _run_node(script, str(PICKER_JS))
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_avatar_rendering_fallback_and_xss_safety(self):
        script = r"""
const assert = require("assert");
const mod = require(process.argv[2]);

// Emoji avatar
const emHtml = mod.renderAvatarHtml({
  emoji: "🐺",
  name: "Torin",
  editable: true,
  targetType: "handle",
  targetKey: "handle:torin",
  targetHandle: "torin",
});
assert.ok(emHtml.startsWith("<button "), "Editable avatar should be a button");
assert.ok(emHtml.includes("is-emoji"));
assert.ok(emHtml.includes(">🐺</button>"));
assert.ok(emHtml.includes('data-epfp-edit="1"'));

// Initial fallback when no emoji
const initHtml = mod.renderAvatarHtml({
  emoji: "",
  name: "Juniper",
  editable: false,
});
assert.ok(initHtml.startsWith("<span "));
assert.ok(initHtml.includes("is-initial"));
assert.ok(initHtml.includes(">J</span>"));

// XSS escaping on labels and attributes + malicious emoji rejection
const xssEmoji = mod.sanitizeEmoji('<img src=x onerror=alert(1)>');
assert.strictEqual(xssEmoji, "");
assert.strictEqual(mod.sanitizeEmoji("Neon"), "");
assert.strictEqual(mod.sanitizeEmoji("antigravity-pro"), "");

const xssHtml = mod.renderAvatarHtml({
  emoji: '"><script>alert(1)</script>',
  name: '<script>x</script>"&\'',
  title: '"><img src=x onerror=alert(2)>',
  targetHandle: 'torin" onclick="bad()',
  editable: true,
});
assert.ok(!xssHtml.includes("<script>"), "Unescaped <script> tag in avatar HTML");
assert.ok(!xssHtml.includes("<img "), "Unescaped <img> tag in avatar HTML");
assert.ok(xssHtml.includes("&lt;script&gt;"));
assert.ok(xssHtml.includes("&quot;"));
assert.ok(xssHtml.includes("&amp;"));

// Assistant role HTML shows true name + emoji + subtle secondary model badge
const roleHtml = mod.renderAssistantRoleHtml(
  { model: "antigravity-pro" },
  { id: "t-sara", display_title: "Sara · Den Lead" },
  [{ handle: "sara", name: "Sara", emoji: "🦊", thread_id: "t-sara" }],
  "Gemini 4 Neon",
  "Full tooltip: antigravity-pro",
  "11:02 PM",
  "antigravity",
  "N"
);
assert.ok(roleHtml.includes("🦊"));
assert.ok(roleHtml.includes('<span class="msg-sender-name">Sara</span>'));
assert.ok(roleHtml.includes('class="epfp-sender-model"'));
assert.ok(roleHtml.includes("Gemini 4 Neon"));
assert.ok(!roleHtml.includes('<span class="msg-sender-name">Gemini 4 Neon</span>'));
console.log("OK");
"""
        proc = _run_node(script, str(PICKER_JS))
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_persistence_and_fake_dom_picker_flow(self):
        script = r"""
const assert = require("assert");
const mod = require(process.argv[2]);

function makeEl(tag) {
  const attrs = {};
  const classes = new Set();
  const listeners = {};
  const el = {
    tagName: String(tag).toUpperCase(),
    nodeType: 1,
    children: [],
    parentNode: null,
    style: {},
    textContent: "",
    value: "",
    id: "",
    type: "",
    placeholder: "",
    _innerHTML: "",
    classList: {
      add(...cs) { cs.forEach(c => c && classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      contains(c) { return classes.has(c); },
      toggle(c, force) {
        const next = force === undefined ? !classes.has(c) : Boolean(force);
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
    },
    get className() { return Array.from(classes).join(" "); },
    set className(v) {
      classes.clear();
      String(v || "").split(/\s+/).filter(Boolean).forEach(c => classes.add(c));
    },
    get innerHTML() { return this._innerHTML; },
    set innerHTML(v) { this._innerHTML = String(v); if (!v) this.children = []; },
    setAttribute(k, v) { attrs[k] = String(v); if (k === "id") this.id = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    insertBefore(c, ref) {
      c.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, c);
      else this.children.push(c);
      return c;
    },
    removeChild(c) {
      const idx = this.children.indexOf(c);
      if (idx >= 0) this.children.splice(idx, 1);
      c.parentNode = null;
      return c;
    },
    addEventListener(type, fn) {
      (listeners[type] = listeners[type] || []).push(fn);
    },
    removeEventListener(type, fn) {
      listeners[type] = (listeners[type] || []).filter(f => f !== fn);
    },
    dispatchEvent(ev) {
      (listeners[ev.type] || []).forEach(fn => fn(ev));
    },
    contains(target) {
      if (target === this) return true;
      return this.children.some(c => c.contains && c.contains(target));
    },
    focus() { el._focused = true; },
    getBoundingClientRect() { return { left: 20, top: 20, bottom: 44, right: 44 }; },
    querySelector(sel) {
      return this.querySelectorAll(sel)[0] || null;
    },
    querySelectorAll(sel) {
      const out = [];
      function walk(node) {
        for (const c of node.children || []) {
          if (matches(c, sel)) out.push(c);
          walk(c);
        }
      }
      function matches(n, s) {
        if (s.startsWith("#")) return n.id === s.slice(1);
        const attrMatch = s.match(/^\[([a-z0-9-]+)(?:="([^"]+)")?\]$/i);
        if (attrMatch) {
          const val = n.getAttribute(attrMatch[1]);
          return attrMatch[2] === undefined ? val !== null : val === attrMatch[2];
        }
        if (s.includes(" ")) {
          // Simple fallback for ".a .b" in our controlled fake DOM
          const last = s.split(/\s+/).pop();
          return matches(n, last);
        }
        const m = s.match(/^([a-z]+)?((?:\.[a-z0-9_-]+)*)((?:\[[a-z0-9-]+(?:="[^"]+")?\])*)$/i);
        if (!m) return false;
        if (m[1] && n.tagName !== m[1].toUpperCase()) return false;
        if (m[2]) {
          for (const cls of m[2].split(".").filter(Boolean)) {
            if (!n.classList.contains(cls)) return false;
          }
        }
        if (m[3]) {
          const re = /\[([a-z0-9-]+)(?:="([^"]+)")?\]/gi;
          let am;
          while ((am = re.exec(m[3])) !== null) {
            const v = n.getAttribute(am[1]);
            if (am[2] === undefined ? v === null : v !== am[2]) return false;
          }
        }
        return true;
      }
      walk(this);
      return out;
    },
  };
  return el;
}

const memStore = {};
const storage = {
  getItem(k) { return Object.prototype.hasOwnProperty.call(memStore, k) ? memStore[k] : null; },
  setItem(k, v) { memStore[k] = String(v); },
};

const fetchCalls = [];
const fetchImpl = async (url, init) => {
  fetchCalls.push({ url, init });
  return { ok: true, status: 200 };
};

const body = makeEl("body");
const header = makeEl("header");
header.id = "threadHeader";
const headerLeft = makeEl("div");
headerLeft.className = "header-left";
const hdrTitle = makeEl("div");
hdrTitle.id = "hdrTitle";
headerLeft.appendChild(hdrTitle);
header.appendChild(headerLeft);
body.appendChild(header);

const rosterRow = makeEl("button");
rosterRow.className = "td-roster-row";
rosterRow.setAttribute("data-roster-session", "t-sara");
const mono = makeEl("span");
mono.className = "td-avatar-monogram";
mono.textContent = "S";
rosterRow.appendChild(mono);
body.appendChild(rosterRow);

const newModal = makeEl("div");
newModal.id = "newModal";
const modalInner = makeEl("div");
modalInner.className = "modal";
const labelField = makeEl("div");
labelField.id = "newLabelField";
modalInner.appendChild(labelField);
newModal.appendChild(modalInner);
body.appendChild(newModal);

const doc = {
  body,
  createElement: makeEl,
  getElementById(id) {
    return body.querySelector("#" + id);
  },
  querySelector(sel) { return body.querySelector(sel); },
  querySelectorAll(sel) { return body.querySelectorAll(sel); },
  addEventListener() {},
  removeEventListener() {},
};

const fakeState = {
  alphas: [{ handle: "sara", name: "Sara", emoji: "🦊", thread_id: "t-sara", builtin: false }],
  sessions: [{ id: "t-sara", display_title: "Sara · Den Lead", alpha_handle: "sara" }],
  activeMeta: { id: "t-sara", display_title: "Sara · Den Lead", alpha_handle: "sara" },
};

mod.reset();
mod.init({ doc, win: { innerWidth: 1280, innerHeight: 800, localStorage: storage, fetch: fetchImpl }, getState: () => fakeState, fetchImpl, storage });

// Header avatar injected with live emoji
const hdrAvatar = headerLeft.querySelector(".epfp-header-avatar");
assert.ok(hdrAvatar, "Header avatar should be injected");
assert.strictEqual(hdrAvatar.textContent, "🦊");

// Team Den Pack Roster monogram upgraded to emoji
assert.strictEqual(mono.textContent, "🦊");
assert.ok(mono.classList.contains("is-epfp-emoji"));

// New Agent picker mounted with "Let agent pick" default
assert.strictEqual(mod.getNewAgentEmoji(), "auto");
assert.ok(doc.getElementById("epfpNewAgentTrigger"));

// Update Sara's emoji PFP -> updates localStorage, remote POST, header, and roster immediately!
mod.setEmojiPfp({ type: "handle", handle: "sara", threadId: "t-sara" }, "🐩").then(() => {
  assert.strictEqual(hdrAvatar.textContent, "🐩");
  assert.strictEqual(mono.textContent, "🐩");
  assert.strictEqual(fetchCalls.length, 1);
  assert.strictEqual(fetchCalls[0].url, "/api/alphas/sara/rename");
  assert.deepStrictEqual(JSON.parse(fetchCalls[0].init.body), { emoji: "🐩" });

  // Open picker: Animals tab active first, supports search + "Let agent pick"
  let selected = null;
  const pop = mod.openPicker(hdrAvatar, { title: "Test", current: "🐩", onSelect: v => { selected = v; } });
  assert.ok(pop, "openPicker should mount popover");
  const firstCat = pop.querySelector(".epfp-cat-btn");
  assert.strictEqual(firstCat.getAttribute("data-cat"), "animals");
  const autoBtn = pop.querySelector(".epfp-auto-btn");
  assert.ok(autoBtn, "Let agent pick button should exist");
  autoBtn.dispatchEvent({ type: "click" });
  assert.strictEqual(selected, "auto");

  // Resetting emoji restores original Pack Roster monogram
  return mod.setEmojiPfp({ type: "handle", handle: "sara", threadId: "t-sara" }, "", { persistRemote: false });
}).then(() => {
  assert.strictEqual(mono.textContent, "S");
  assert.ok(!mono.classList.contains("is-epfp-emoji"));
  console.log("OK");
}).catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        proc = _run_node(script, str(PICKER_JS))
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_projects_and_den_lead_resolution_and_empty_alphas_preservation(self):
        script = r"""
const assert = require("assert");
const mod = require(process.argv[2]);

function makeEl(tag) {
  const attrs = {};
  const classes = new Set();
  const el = {
    tagName: String(tag).toUpperCase(),
    nodeType: 1,
    children: [],
    parentNode: null,
    style: {},
    textContent: "",
    id: "",
    type: "",
    classList: {
      add(...cs) { cs.forEach(c => c && classes.add(c)); },
      remove(...cs) { cs.forEach(c => classes.delete(c)); },
      contains(c) { return classes.has(c); },
      toggle(c, force) {
        const next = force === undefined ? !classes.has(c) : Boolean(force);
        if (next) classes.add(c); else classes.delete(c);
        return next;
      },
    },
    get className() { return Array.from(classes).join(" "); },
    set className(v) {
      classes.clear();
      String(v || "").split(/\s+/).filter(Boolean).forEach(c => classes.add(c));
    },
    setAttribute(k, v) { attrs[k] = String(v); if (k === "id") this.id = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null; },
    removeAttribute(k) { delete attrs[k]; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
    insertBefore(c, ref) {
      c.parentNode = this;
      const idx = ref ? this.children.indexOf(ref) : -1;
      if (idx >= 0) this.children.splice(idx, 0, c);
      else this.children.push(c);
      return c;
    },
    removeChild(c) {
      const idx = this.children.indexOf(c);
      if (idx >= 0) this.children.splice(idx, 1);
      c.parentNode = null;
      return c;
    },
    querySelector(sel) { return this.querySelectorAll(sel)[0] || null; },
    querySelectorAll(sel) {
      const out = [];
      function walk(node) {
        for (const c of node.children || []) {
          if (matches(c, sel)) out.push(c);
          walk(c);
        }
      }
      function matches(n, s) {
        if (s.startsWith("#")) return n.id === s.slice(1);
        if (s.includes(" ")) return matches(n, s.split(/\s+/).pop());
        const m = s.match(/^([a-z]+)?((?:\.[a-z0-9_-]+)*)((?:\[[a-z0-9-]+(?:="[^"]+")?\])*)$/i);
        if (!m) return false;
        if (m[1] && n.tagName !== m[1].toUpperCase()) return false;
        if (m[2]) {
          for (const cls of m[2].split(".").filter(Boolean)) {
            if (!n.classList.contains(cls)) return false;
          }
        }
        if (m[3]) {
          const re = /\[([a-z0-9-]+)(?:="([^"]+)")?\]/gi;
          let am;
          while ((am = re.exec(m[3])) !== null) {
            const v = n.getAttribute(am[1]);
            if (am[2] === undefined ? v === null : v !== am[2]) return false;
          }
        }
        return true;
      }
      walk(this);
      return out;
    },
  };
  return el;
}

const memStore = {};
const storage = {
  getItem(k) { return Object.prototype.hasOwnProperty.call(memStore, k) ? memStore[k] : null; },
  setItem(k, v) { memStore[k] = String(v); },
};

const body = makeEl("body");
const header = makeEl("header");
header.id = "threadHeader";
const headerLeft = makeEl("div");
headerLeft.className = "header-left";
const hdrTitle = makeEl("div");
hdrTitle.id = "hdrTitle";
headerLeft.appendChild(hdrTitle);
header.appendChild(headerLeft);
body.appendChild(header);

// Sidebar item & Pack Roster row WITHOUT session.alpha_handle
const sideItem = makeEl("div");
sideItem.className = "session-item";
sideItem.setAttribute("data-id", "t-proj-lead");
const classicSide = makeEl("span");
classicSide.className = "epfp-avatar epfp-sidebar-avatar is-initial";
classicSide.setAttribute("data-epfp-type", "thread");
classicSide.setAttribute("data-epfp-key", "thread:t-proj-lead");
classicSide.setAttribute("data-epfp-thread", "t-proj-lead");
classicSide.setAttribute("data-epfp-name", "Torin");
classicSide.textContent = "T";
sideItem.appendChild(classicSide);
body.appendChild(sideItem);

const packItem = makeEl("div");
packItem.className = "session-item";
packItem.setAttribute("data-id", "t-pack-lead");
const packWrap = makeEl("div");
packWrap.className = "td-avatar-wrap";
const packMono = makeEl("span");
packMono.className = "td-avatar-monogram";
packMono.textContent = "S";
packWrap.appendChild(packMono);
packItem.appendChild(packWrap);
body.appendChild(packItem);

const seatItem = makeEl("button");
seatItem.className = "td-roster-row";
seatItem.setAttribute("data-roster-session", "t-seat-1");
const seatMono = makeEl("span");
seatMono.className = "td-avatar-monogram";
seatMono.textContent = "L";
seatItem.appendChild(seatMono);
body.appendChild(seatItem);

const denItem = makeEl("button");
denItem.className = "td-roster-row";
denItem.setAttribute("data-roster-session", "t-den-lead");
const denMono = makeEl("span");
denMono.className = "td-avatar-monogram";
denMono.textContent = "W";
denItem.appendChild(denMono);
body.appendChild(denItem);

// Pre-rendered server-side emoji avatar (no local override, alphas not yet loaded)
const preMsg = makeEl("span");
preMsg.className = "epfp-avatar msg-avatar is-emoji";
preMsg.setAttribute("data-epfp-type", "thread");
preMsg.setAttribute("data-epfp-key", "thread:t-server-only");
preMsg.setAttribute("data-epfp-thread", "t-server-only");
preMsg.setAttribute("data-epfp-name", "Juniper");
preMsg.textContent = "🐩";

const doc = {
  body,
  createElement: makeEl,
  getElementById(id) { return body.querySelector("#" + id); },
  querySelector(sel) { return body.querySelector(sel); },
  querySelectorAll(sel) { return body.querySelectorAll(sel); },
  addEventListener() {},
  removeEventListener() {},
};

// Notice: NO session.alpha_handle and NO alpha.thread_id!
const fakeState = {
  alphas: [
    { handle: "torin", name: "Torin", emoji: "🐺" },
    { handle: "sable", name: "Sable", emoji: "🦉" },
    { handle: "luna", name: "Luna", emoji: "🌙" },
    { handle: "wolfe", name: "Wolfe", emoji: "🦊" },
  ],
  denLead: { thread_id: "t-den-lead", alpha_handle: "wolfe" },
  projects: [
    {
      id: "proj_1",
      lead_thread_id: "t-proj-lead",
      lead_alpha_handle: "torin",
      packs: [{ id: "pk_1", lead_thread_id: "t-pack-lead", lead_alpha_handle: "sable" }],
      alpha_seats: [{ thread_id: "t-seat-1", handle: "luna" }],
    },
  ],
  sessions: [
    { id: "t-proj-lead", display_title: "Lead Thread" },
    { id: "t-pack-lead", display_title: "Pack Thread" },
    { id: "t-seat-1", display_title: "Seat Thread" },
    { id: "t-den-lead", display_title: "Den Thread" },
  ],
  activeMeta: { id: "t-proj-lead", display_title: "Lead Thread" },
};

mod.reset();
mod.init({ doc, win: { innerWidth: 1280, innerHeight: 800, localStorage: storage }, getState: () => fakeState, storage });

// All 4 thread->alpha mappings resolve via state.projects / state.denLead
const hdrAvatar = headerLeft.querySelector(".epfp-header-avatar");
assert.ok(hdrAvatar, "Header avatar should be mounted");
assert.strictEqual(hdrAvatar.textContent, "🐺", "Header should resolve via proj.lead_thread_id");
assert.strictEqual(classicSide.textContent, "🐺", "Sidebar should resolve via proj.lead_thread_id");
assert.strictEqual(packMono.textContent, "🦉", "Pack row should resolve via proj.packs[].lead_thread_id");
assert.strictEqual(seatMono.textContent, "🌙", "Seat row should resolve via proj.alpha_seats[].thread_id");
assert.strictEqual(denMono.textContent, "🦊", "Den Lead row should resolve via state.denLead.thread_id");

// Now simulate state.alphas temporarily empty on refreshAll() / enhanceTeamDenAvatars()
// (including a pre-rendered server-side emoji node inserted before alphas loads)
body.appendChild(preMsg);
fakeState.alphas = [];
mod.refreshAll();
assert.strictEqual(hdrAvatar.textContent, "🐺", "Header emoji must be preserved while alphas is empty");
assert.strictEqual(classicSide.textContent, "🐺", "Sidebar emoji must be preserved while alphas is empty");
assert.strictEqual(packMono.textContent, "🦉", "Team Den monogram must be preserved while alphas is empty");
assert.strictEqual(seatMono.textContent, "🌙", "Pack Roster emoji must be preserved while alphas is empty");
assert.strictEqual(denMono.textContent, "🦊", "Den Lead emoji must be preserved while alphas is empty");
assert.strictEqual(preMsg.textContent, "🐩", "Pre-rendered server-side emoji must be preserved while alphas is empty");
assert.ok(preMsg.classList.contains("is-emoji"));

// Explicit clear still clears even when alphas is empty
mod.setEmojiPfp({ type: "thread", threadId: "t-server-only" }, "", { persistRemote: false }).then(() => {
  assert.strictEqual(preMsg.textContent, "J", "Explicit clear must reset pre-rendered emoji");
  assert.ok(preMsg.classList.contains("is-initial"));
  console.log("OK");
}).catch(err => {
  console.error(err);
  process.exit(1);
});
"""
        proc = _run_node(script, str(PICKER_JS))
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_builtin_roster_alphas_neon_codex_luna_display_true_names(self):
        script = r"""
const assert = require("assert");
const mod = require(process.argv[2]);

const alphas = [
  { handle: "neon", name: "Neon", emoji: "⚡", builtin: true },
  { handle: "codex", name: "Codex", emoji: "🤖", builtin: true },
  { handle: "luna", name: "Luna", emoji: "🌙", builtin: false },
  { handle: "sara", name: "Sara", emoji: "🦊", thread_id: "t-sara" },
  { handle: "bad", name: "antigravity-pro", emoji: "🧪" },
];

const fakeState = {
  alphas,
  denLead: { thread_id: "t-neon", alpha_handle: "neon" },
  projects: [
    {
      id: "proj_1",
      lead_thread_id: "t-codex",
      lead_alpha_handle: "codex",
      alpha_seats: [{ thread_id: "t-luna", handle: "luna" }],
    },
  ],
};

mod.reset();
mod.init({ getState: () => fakeState });

// Built-in Alphas Neon & Codex + explicit roster Alpha Luna MUST display their persona names
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { sender: "antigravity-pro", model: "antigravity-pro" },
    meta: { id: "t-neon" },
    alphas,
  }),
  "Neon"
);
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { sender: "codex-gpt", model: "codex-gpt" },
    meta: { id: "t-codex" },
    alphas,
  }),
  "Codex"
);
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { sender: "local-basalt", model: "local-basalt" },
    meta: { id: "t-luna" },
    alphas,
  }),
  "Luna"
);
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { sender: "Neon", model: "antigravity-pro" },
    meta: { id: "t-neon", alpha_handle: "neon" },
    alphas,
  }),
  "Neon"
);

// Sara still wins over bare item.sender="Neon" when Sara is the thread's roster Alpha
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { sender: "Neon", model: "antigravity-pro" },
    meta: { id: "t-sara", label: "Sara — Den Lead" },
    alphas,
  }),
  "Sara"
);

// Roster Alpha with corrupted raw model slug name MUST still be suppressed
assert.strictEqual(
  mod.resolveTrueSenderName({
    item: { sender: "antigravity-pro", model: "antigravity-pro" },
    meta: { id: "t-bad", alpha_handle: "bad" },
    alphas,
  }),
  "Bad"
);

// Raw model slugs & unknown non-roster bare tokens MUST still never leak
for (const slug of ["antigravity-pro", "codex-gpt", "local-basalt", "claude-opus-4-7", "gpt-5", "neon", "codex", "luna"]) {
  const resolved = mod.resolveTrueSenderName({
    item: { sender: slug, model: slug, sender_meta: { name: slug } },
    meta: { id: "t-unlinked", label: slug, role: "pup" },
    alphas: [],
  });
  assert.strictEqual(resolved, "Pup", "Unlinked token leaked: " + slug + " -> " + resolved);
}

console.log("OK");
"""
        proc = _run_node(script, str(PICKER_JS))
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


class EmojiPfpServerLaunchTests(unittest.TestCase):
    def test_upsert_alpha_and_execute_launch_pass_emoji(self):
        from unittest import mock

        from tests import _isolation

        _isolation.install_test_sandbox()
        if str(WOLFEDEN_DIR) not in sys.path:
            sys.path.insert(0, str(WOLFEDEN_DIR))
        import council
        import server

        with tempfile.TemporaryDirectory(prefix="wd-epfp-alpha-") as tmpdir:
            alphas_file = pathlib.Path(tmpdir) / "wolfeden-alphas.json"

            # Direct council.upsert_alpha validation
            created = council.upsert_alpha(
                {"handle": "juniper", "name": "Juniper", "emoji": "🐩"},
                path=alphas_file,
            )
            self.assertEqual(created.get("emoji"), "🐩")

            # "auto" and omitted emoji preserve existing emoji
            updated_auto = council.upsert_alpha(
                {"handle": "juniper", "name": "Juniper", "emoji": "auto"},
                path=alphas_file,
            )
            self.assertEqual(updated_auto.get("emoji"), "🐩")

            # Overlong / unsafe emoji rejected
            with self.assertRaises(ValueError):
                council.upsert_alpha(
                    {"handle": "juniper", "name": "Juniper", "emoji": "x" * 20},
                    path=alphas_file,
                )
            with self.assertRaises(ValueError):
                council.upsert_alpha(
                    {"handle": "juniper", "name": "Juniper", "emoji": "<script>"},
                    path=alphas_file,
                )

            # _execute_launch passes alpha_profile.emoji through to _council.upsert_alpha
            class _StopAfterUpsert(Exception):
                pass

            captured: list[dict] = []
            real_upsert = council.upsert_alpha

            def _fake_upsert(body):
                captured.append(dict(body))
                return real_upsert(body, path=alphas_file)

            base_payload = {
                "tier": "alpha",
                "model": "claude-opus-4-6",
                "permission_mode": "default",
                "effort": "medium",
                "cwd": tmpdir,
                "prompt": "Hello",
                "alpha_profile": {"name": "Pip", "handle": "pip", "emoji": "🦊"},
            }
            with (
                mock.patch.object(server, "_is_valid_run_model", return_value=True),
                mock.patch.object(server._council, "upsert_alpha", side_effect=_fake_upsert),
                mock.patch.object(server, "_compute_spend_guard_stale", side_effect=_StopAfterUpsert),
            ):
                with self.assertRaises(_StopAfterUpsert):
                    server._execute_launch(base_payload)

            self.assertEqual(len(captured), 1)
            self.assertEqual(captured[0].get("emoji"), "🦊")
            self.assertEqual(council.find_alpha("pip", path=alphas_file).get("emoji"), "🦊")

            # "auto" emoji is omitted from upsert payload so it never persists literally
            auto_payload = dict(base_payload, alpha_profile={"name": "Pip", "handle": "pip", "emoji": "auto"})
            with (
                mock.patch.object(server, "_is_valid_run_model", return_value=True),
                mock.patch.object(server._council, "upsert_alpha", side_effect=_fake_upsert),
                mock.patch.object(server, "_compute_spend_guard_stale", side_effect=_StopAfterUpsert),
            ):
                with self.assertRaises(_StopAfterUpsert):
                    server._execute_launch(auto_payload)

            self.assertEqual(len(captured), 2)
            self.assertNotIn("emoji", captured[1])
            self.assertEqual(council.find_alpha("pip", path=alphas_file).get("emoji"), "🦊")


if __name__ == "__main__":
    unittest.main()
