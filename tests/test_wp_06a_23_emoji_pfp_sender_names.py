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
        proc = subprocess.run(
            [sys.executable, str(FREEZE_SCRIPT), "--strict"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        self.assertIn("0 violation(s)", proc.stdout)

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


if __name__ == "__main__":
    unittest.main()
