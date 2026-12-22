#!/usr/bin/env python3
"""Hermetic tests for Team Den Layout Mode Phase 3 (Bead wp-06a.16).

Verifies:
1. Static invariants in packages/wolfeden/index.html and
   packages/wolfeden/js/team-den-phase3.js (markers, Classic-mode isolation,
   LF endings, preserved 5 Classic data-dtab tabs, #tdTypingPresence placement
   above #composerWrap, Warm Parchment Light parity, reduced-motion guard, and
   node --check).
2. Pure JS helpers in packages/wolfeden/js/team-den-phase3.js via Node.js
   (callback folding thresholds, thread pill formatting, local reaction toggle
   & persistence without network/LLM calls, live typing/working presence copy
   for 0/1/2/3+ agents, and XSS-safe thread drawer HTML rendering).
3. Simulated-DOM controller lifecycle via Node.js (folding verbose & grouped
   beta_callback messages into 1-line clickable pills, opening right-drawer
   Thread panel + inline expand toggle, floating quick-action bar + persisted
   reaction chips firing zero reply requests, live typing presence above
   #composerWrap, and complete cleanup when switching back to Classic).

100% hermetic: installs tests._isolation sandbox and runs Node in throwaway
temp files without touching live WolfeDen state.
"""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
MODULE_JS = WOLFEDEN_DIR / "js" / "team-den-phase3.js"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

_MARKER_CSS = "/* --- Team Den Layout Mode Phase 3 (wp-06a.16) --- */"
_MARKER_CSS_END = "/* --- End Team Den Layout Mode Phase 3 (wp-06a.16) --- */"


def _extract_block(text: str, start_marker: str, end_marker: str) -> str:
    assert text.count(start_marker) == 1, f"marker not unique: {start_marker!r}"
    assert text.count(end_marker) == 1, f"marker not unique: {end_marker!r}"
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


def _run_node(script: str) -> dict:
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node binary not available")
    with tempfile.TemporaryDirectory() as tmp:
        script_path = pathlib.Path(tmp) / "run.js"
        script_path.write_text(script, encoding="utf-8", newline="\n")
        proc = subprocess.run(
            [node, str(script_path)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return json.loads(proc.stdout.strip())


class TestTeamDenPhase3Static(unittest.TestCase):
    """Static invariants for index.html and team-den-phase3.js."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = INDEX_HTML.read_bytes()
        cls.js_bytes = MODULE_JS.read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")

    def test_files_exist_and_use_lf_endings(self) -> None:
        self.assertTrue(MODULE_JS.is_file())
        self.assertTrue(INDEX_HTML.is_file())
        self.assertNotIn(b"\r\n", self.js_bytes, "team-den-phase3.js must use LF endings")
        self.assertNotIn(b"\r\n", self.html_bytes, "index.html must use LF endings")

    def test_css_markers_classic_isolation_and_theme_parity(self) -> None:
        block = _extract_block(self.html, _MARKER_CSS, _MARKER_CSS_END)
        p2_end = "/* --- End Team Den Layout Mode Phase 2 (wp-06a.15) --- */"
        self.assertIn(p2_end, self.html)
        self.assertLess(self.html.index(p2_end), self.html.index(_MARKER_CSS))
        self.assertLess(self.html.index(_MARKER_CSS_END), self.html.index("</style>"))

        for sel in (
            ".td-thread-pill",
            ".td-quick-actions",
            ".td-reactions-bar",
            ".td-typing-presence",
            ".td-drawer-thread-tab",
            ".td-drawer-thread-body",
        ):
            self.assertIn(sel, block, f"Missing Classic-isolation selector: {sel}")
        self.assertIn("display: none;", block)

        for sel in (
            'html[data-layout="team-den"] .td-thread-pill',
            'html[data-layout="team-den"] .td-quick-actions',
            'html[data-layout="team-den"] .td-reaction-chip.is-reacted',
            'html[data-layout="team-den"] .td-typing-presence.is-visible',
            'html[data-theme="light"][data-layout="team-den"]',
            'html[data-layout="team-den"] body.theme-light',
            "prefers-reduced-motion: reduce",
        ):
            self.assertIn(sel, block, f"Missing Phase 3 CSS rule: {sel}")

    def test_markup_wiring_and_classic_drawer_invariant(self) -> None:
        self.assertIn('id="tdTypingPresence"', self.html)
        self.assertIn('<script src="/js/team-den-phase3.js"></script>', self.html)
        self.assertIn("WolfeDenTeamDenPhase3.onSidebarRendered", self.html)

        # #tdTypingPresence sits immediately above #composerWrap
        typing_pos = self.html.index('id="tdTypingPresence"')
        composer_pos = self.html.index('id="composerWrap"')
        self.assertLess(typing_pos, composer_pos)
        self.assertLess(composer_pos - typing_pos, 220)

        # Classic #sideDrawer keeps exactly 5 data-dtab= attributes
        drawer_start = self.html.index('<aside class="side-drawer" id="sideDrawer"')
        drawer_end = self.html.index("</aside>", drawer_start)
        self.assertEqual(self.html[drawer_start:drawer_end].count("data-dtab="), 5)

    def test_node_syntax_check(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available")
        proc = subprocess.run(
            [node, "--check", str(MODULE_JS)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")


class TestTeamDenPhase3PureHelpers(unittest.TestCase):
    """Pure JS helper unit tests via Node.js."""

    def test_folding_reactions_typing_and_drawer_html(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
const api = require({mod_path});

const foldShortSingle = api.shouldFoldCallback("All green.", 1);
const foldLongSingle = api.shouldFoldCallback("A".repeat(160), 1);
const foldMultiLine = api.shouldFoldCallback("Line 1\\nLine 2\\nLine 3", 1);
const foldGroupedTwo = api.shouldFoldCallback("Done.", 2);

const pill1 = api.formatThreadPillLabel(1, "Built module and ran 14 tests");
const pill3 = api.formatThreadPillLabel(3, "x".repeat(90));

const storeMap = new Map();
const fakeStorage = {{
  getItem(k) {{ return storeMap.has(k) ? storeMap.get(k) : null; }},
  setItem(k, v) {{ storeMap.set(k, String(v)); }},
}};

const r1 = api.toggleMessageReaction("t1", "idx:5", "👀", fakeStorage);
const r2 = api.toggleMessageReaction("t1", "idx:5", "🚀", fakeStorage);
const r3 = api.toggleMessageReaction("t1", "idx:5", "👀", fakeStorage);
const persisted = api.getMessageReactions("t1", "idx:5", fakeStorage);

const sessions = [
  {{ id: "a1", role: "alpha", status: "running", title: "🐩 Sable · UI/UX" }},
  {{ id: "p1", role: "pup", parent_id: "a1", status: "running", title: "Phase 3 Builder" }},
  {{ id: "p2", role: "pup", parent_id: "a1", status: "running", title: "Reviewer Pup" }},
  {{ id: "p3", role: "pup", parent_id: "a1", status: "done", title: "Done Pup" }},
  {{ id: "a2", role: "alpha", status: "done", title: "Torin" }},
];
const typingNone = api.computeTypingPresence(sessions, "a2");
const typingOne = api.computeTypingPresence([sessions[0]], "a1");
const typingTwo = api.computeTypingPresence([sessions[0], sessions[1]], "a1");
const typingThree = api.computeTypingPresence(sessions, "a1");

const drawerHtml = api.renderThreadDrawerHtml({{
  title: "<img onerror=alert(1)> Pup",
  replies: [
    {{ sender: "Builder <Pup>", meta: "callback", timestamp: "1:45 AM", body: "Ran tests\\nAll ok", details: "run_id=123" }}
  ]
}});

console.log(JSON.stringify({{
  defaultReactionsCount: api.DEFAULT_REACTIONS.length,
  foldShortSingle,
  foldLongSingle,
  foldMultiLine,
  foldGroupedTwo,
  pill1,
  pill3,
  r1,
  r2,
  r3,
  persisted,
  typingNone,
  typingOne,
  typingTwo,
  typingThree,
  drawerEscapedTitle: drawerHtml.indexOf("&lt;img onerror=alert(1)&gt;") !== -1,
  drawerHasRawImg: drawerHtml.indexOf("<img ") !== -1,
  drawerHasDetails: drawerHtml.indexOf("run_id=123") !== -1,
}}));
"""
        res = _run_node(script)
        self.assertEqual(res["defaultReactionsCount"], 4)
        self.assertFalse(res["foldShortSingle"])
        self.assertTrue(res["foldLongSingle"])
        self.assertTrue(res["foldMultiLine"])
        self.assertTrue(res["foldGroupedTwo"])
        self.assertIn("1 reply", res["pill1"]["countText"])
        self.assertIn("3 replies", res["pill3"]["countText"])
        self.assertTrue(res["pill3"]["snippet"].endswith("\u2026"))

        self.assertEqual(res["r1"], {chr(0x1F440): 1})
        self.assertEqual(res["r2"], {chr(0x1F440): 1, chr(0x1F680): 1})
        self.assertEqual(res["r3"], {chr(0x1F680): 1})
        self.assertEqual(res["persisted"], {chr(0x1F680): 1})

        self.assertFalse(res["typingNone"]["visible"])
        self.assertTrue(res["typingOne"]["visible"])
        self.assertIn("is working", res["typingOne"]["text"])
        self.assertIn("and", res["typingTwo"]["text"])
        self.assertIn("1 other are working", res["typingThree"]["text"])

        self.assertTrue(res["drawerEscapedTitle"])
        self.assertFalse(res["drawerHasRawImg"])
        self.assertTrue(res["drawerHasDetails"])


class TestTeamDenPhase3DomController(unittest.TestCase):
    """Simulated-DOM controller lifecycle tests via Node.js."""

    def test_thread_pills_drawer_reactions_typing_and_classic_cleanup(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
const api = require({mod_path});

function makeClassList(el) {{
  const set = new Set();
  return {{
    add() {{ for (const c of arguments) if (c) set.add(c); }},
    remove() {{ for (const c of arguments) set.delete(c); }},
    contains(c) {{ return set.has(c); }},
    toggle(c, force) {{
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      return next;
    }},
    _set: set,
  }};
}}

function matches(el, sel) {{
  if (!el || !sel) return false;
  const s = sel.trim();
  if (s.startsWith(".")) return el.classList.contains(s.slice(1));
  if (s.startsWith("#")) return el.id === s.slice(1);
  const m = s.match(/^\\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\\]$/);
  if (m) return m[2] !== undefined ? el.getAttribute(m[1]) === m[2] : el.getAttribute(m[1]) !== null;
  return false;
}}

function queryAll(root, sel) {{
  const out = [];
  (function walk(node) {{
    for (const c of node.children || []) {{
      if (matches(c, sel)) out.push(c);
      walk(c);
    }}
  }})(root);
  return out;
}}

function makeEl(tag, id) {{
  const el = {{
    tagName: String(tag || "DIV").toUpperCase(),
    id: id || "",
    attrs: Object.create(null),
    style: {{}},
    children: [],
    parentNode: null,
    listeners: Object.create(null),
    _text: "",
    _innerHTML: "",
    get firstChild() {{ return this.children[0] || null; }},
    get className() {{ return Array.from(this.classList._set).join(" "); }},
    set className(val) {{
      this.classList._set.clear();
      String(val || "").split(/\\s+/).filter(Boolean).forEach(c => this.classList._set.add(c));
    }},
    get textContent() {{
      if (this.children.length === 0) return this._text;
      return this._text + this.children.map(c => c.textContent).join("");
    }},
    set textContent(v) {{ this._text = String(v == null ? "" : v); this.children = []; }},
    get innerHTML() {{ return this._innerHTML; }},
    set innerHTML(v) {{ this._innerHTML = String(v == null ? "" : v); }},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return k in this.attrs ? this.attrs[k] : null; }},
    removeAttribute(k) {{ delete this.attrs[k]; }},
    appendChild(child) {{
      if (!child) return child;
      child.parentNode = this;
      this.children.push(child);
      return child;
    }},
    removeChild(child) {{
      const idx = this.children.indexOf(child);
      if (idx !== -1) {{ this.children.splice(idx, 1); child.parentNode = null; }}
      return child;
    }},
    addEventListener(type, fn) {{
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    }},
    dispatch(type, ev) {{
      const base = Object.assign({{ target: this, _stopped: false, stopPropagation() {{ this._stopped = true; }} }}, ev || {{}});
      let cur = this;
      while (cur) {{
        for (const fn of (cur.listeners && cur.listeners[type] ? cur.listeners[type] : [])) fn(base);
        if (base._stopped) break;
        cur = cur.parentNode;
      }}
    }},
    click() {{ this.dispatch("click"); }},
    closest(sel) {{
      let cur = this;
      while (cur) {{ if (matches(cur, sel)) return cur; cur = cur.parentNode; }}
      return null;
    }},
    querySelector(sel) {{ return queryAll(this, sel)[0] || null; }},
    querySelectorAll(sel) {{ return queryAll(this, sel); }},
  }};
  el.classList = makeClassList(el);
  return el;
}}

const idMap = new Map();
function reg(el) {{ if (el.id) idMap.set(el.id, el); return el; }}
const htmlEl = makeEl("HTML");
htmlEl.setAttribute("data-layout", "team-den");

const doc = {{
  documentElement: htmlEl,
  getElementById(id) {{ return idMap.get(id) || null; }},
  createElement(tag) {{
    const e = makeEl(tag);
    return new Proxy(e, {{
      set(target, prop, val) {{
        target[prop] = val;
        if (prop === "id" && val) idMap.set(val, target);
        return true;
      }}
    }});
  }},
}};

const storeMap = new Map();
const fakeStorage = {{
  getItem(k) {{ return storeMap.has(k) ? storeMap.get(k) : null; }},
  setItem(k, v) {{ storeMap.set(k, String(v)); }},
}};

const sideDrawer = reg(makeEl("ASIDE", "sideDrawer"));
const drawerTabs = makeEl("DIV"); drawerTabs.className = "drawer-tabs";
const drawerTabArtifacts = reg(makeEl("BUTTON", "drawerTabArtifacts"));
drawerTabArtifacts.className = "drawer-tab active";
drawerTabArtifacts.setAttribute("data-dtab", "artifacts");
drawerTabs.appendChild(drawerTabArtifacts);
const drawerArtifactsBody = reg(makeEl("DIV", "drawerArtifactsBody"));
drawerArtifactsBody.className = "drawer-body";
drawerArtifactsBody.setAttribute("data-dbody", "artifacts");
sideDrawer.appendChild(drawerTabs);
sideDrawer.appendChild(drawerArtifactsBody);

const typingEl = reg(makeEl("DIV", "tdTypingPresence"));
const threadInner = reg(makeEl("DIV", "threadInner"));

// 1. Add a normal assistant message
const msgAsst = makeEl("DIV");
msgAsst.className = "msg-assistant";
msgAsst.setAttribute("data-msg-index", "1");
const asstMd = makeEl("DIV"); asstMd.className = "md"; asstMd.textContent = "Phase 2 landed cleanly!";
msgAsst.appendChild(asstMd);
threadInner.appendChild(msgAsst);

// 2. Add two consecutive verbose beta_callback messages
function makeCallbackMsg(idx, sender, body) {{
  const m = makeEl("DIV");
  m.className = "msg-agent kind-beta_callback";
  m.setAttribute("data-sender-kind", "beta_callback");
  m.setAttribute("data-msg-index", String(idx));
  const sn = makeEl("SPAN"); sn.className = "msg-sender-name"; sn.textContent = sender;
  const md = makeEl("DIV"); md.className = "md"; md.textContent = body;
  m.appendChild(sn); m.appendChild(md);
  return m;
}}
const cb1 = makeCallbackMsg(2, "Builder Pup", "Completed step 1 with 12 unit tests passing and verified LF line endings.");
const cb2 = makeCallbackMsg(3, "Builder Pup", "Completed step 2 with zero regressions.");
threadInner.appendChild(cb1);
threadInner.appendChild(cb2);

let fetchCalls = 0;
const fakeWin = {{
  localStorage: fakeStorage,
  fetch: () => {{ fetchCalls += 1; }},
  setTimeout: (fn) => {{ fn(); return 1; }},
}};
const bridge = {{
  getActiveId: () => "alpha_sable",
  getSessions: () => [
    {{ id: "alpha_sable", role: "alpha", status: "done", title: "🐩 Sable · UI/UX" }},
    {{ id: "pup_p3", role: "pup", parent_id: "alpha_sable", status: "running", title: "Phase 3 Pup" }},
  ],
  setDrawerOpen: (open) => sideDrawer.classList.toggle("open", open),
}};

api.initTeamDenPhase3(doc, fakeWin, bridge);

// Verify callback folding into 1 pill covering 2 replies
const pillBtn = cb1.querySelector(".td-thread-pill");
const pillText = pillBtn ? pillBtn.textContent : "";
const cb2Hidden = cb2.classList.contains("td-callback-grouped-hidden");

// Click thread pill -> opens #sideDrawer Thread tab with both replies
pillBtn.click();
const threadTab = doc.getElementById("drawerTabThread");
const threadBody = doc.getElementById("drawerThreadBody");
const threadDrawerOpened = threadTab.classList.contains("active") && threadBody.style.display === "flex";
const threadDrawerHasBoth = threadBody.innerHTML.indexOf("2 replies") !== -1 && threadBody.innerHTML.indexOf("Completed step 2") !== -1;

// Click emoji reaction button on assistant message -> persists locally with ZERO network/LLM fetch
const reactBtn = msgAsst.querySelector(".td-quick-react-btn");
reactBtn.click();
const chipAfterAdd = msgAsst.querySelector(".td-reaction-chip");
const chipTextAfterAdd = chipAfterAdd ? chipAfterAdd.textContent : "";
// Toggle it back off via chip click
chipAfterAdd.click();
const chipAfterRemove = msgAsst.querySelector(".td-reaction-chip");

// Verify live typing presence above #composerWrap and no redundant DOM rewrites on unchanged poll
const typingVisible = typingEl.classList.contains("is-visible");
const typingHtml = typingEl.innerHTML;
let typingRewrites = 0;
Object.defineProperty(typingEl, "innerHTML", {{
  get() {{ return this._innerHTML; }},
  set(v) {{ typingRewrites += 1; this._innerHTML = String(v == null ? "" : v); }},
  configurable: true,
}});
api.syncTypingPresence(doc, bridge, fakeWin);
const typingNoRedundantRewrite = typingRewrites === 0;

// Switch back to Classic -> unfolds callbacks, hides typing, deactivates thread drawer tab
htmlEl.setAttribute("data-layout", "classic");
api.handleLayoutModeChanged(doc, bridge, fakeWin, fakeStorage);
const unfoldedInClassic = !cb1.classList.contains("td-callback-folded") && !cb2.classList.contains("td-callback-grouped-hidden");
const typingHiddenInClassic = !typingEl.classList.contains("is-visible");
const threadTabClosedInClassic = !threadTab.classList.contains("active");

console.log(JSON.stringify({{
  pillText,
  cb2Hidden,
  threadDrawerOpened,
  threadDrawerHasBoth,
  threadTabHasClassicDtab: threadTab.getAttribute("data-dtab"),
  chipTextAfterAdd,
  chipRemovedCleanly: chipAfterRemove === null,
  fetchCalls,
  typingVisible,
  typingHasPup: typingHtml.indexOf("Phase 3 Pup is working") !== -1,
  typingNoRedundantRewrite,
  unfoldedInClassic,
  typingHiddenInClassic,
  threadTabClosedInClassic,
}}));
"""
        res = _run_node(script)
        self.assertIn("2 replies", res["pillText"])
        self.assertTrue(res["cb2Hidden"])
        self.assertTrue(res["threadDrawerOpened"])
        self.assertTrue(res["threadDrawerHasBoth"])
        self.assertIsNone(res["threadTabHasClassicDtab"])
        self.assertEqual(res["chipTextAfterAdd"], chr(0x1F440) + " 1")
        self.assertTrue(res["chipRemovedCleanly"])
        self.assertEqual(res["fetchCalls"], 0)
        self.assertTrue(res["typingVisible"])
        self.assertTrue(res["typingHasPup"])
        self.assertTrue(res["typingNoRedundantRewrite"])
        self.assertTrue(res["unfoldedInClassic"])
        self.assertTrue(res["typingHiddenInClassic"])
        self.assertTrue(res["threadTabClosedInClassic"])


if __name__ == "__main__":
    unittest.main()
