#!/usr/bin/env python3
"""Hermetic tests for Team Den Layout Mode Phase 1 (Bead wp-06a.14).

Verifies:
1. Static invariants in packages/wolfeden/index.html (markers, Classic-mode
   isolation, 4-plane warm obsidian & parchment tokens, toggle buttons, script
   wiring, pre-paint boot script, LF line endings, and node --check syntax).
2. Pure JS helpers in packages/wolfeden/js/team-den-layout.js executed via
   Node.js (constants, normalization, localStorage persistence, message
   classification, 7-minute grouping + breaks, casual origin label formatting,
   timestamp parsing).
3. Simulated-DOM controller tests via Node.js (pre-paint boot script,
   Classic -> Team Den -> Compact -> Cozy -> Classic toggles, idempotent DOM
   enhancement, cleanup on return to Classic, MutationObserver safety, and
   double-init listener guard).

100% hermetic: installs tests._isolation sandbox at module load and runs Node
in throwaway temp directories without touching live WolfeDen state.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
MODULE_JS = WOLFEDEN_DIR / "js" / "team-den-layout.js"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

_MARKER_CSS = "/* --- Team Den Layout Mode Phase 1 (wp-06a.14) --- */"
_MARKER_CSS_END = "/* --- End Team Den Layout Mode Phase 1 (wp-06a.14) --- */"


def _extract_inline_scripts(html: str) -> list[str]:
    return re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S)


def _extract_block(text: str, start_marker: str, end_marker: str) -> str:
    assert text.count(start_marker) == 1, f"marker not unique: {start_marker!r}"
    assert text.count(end_marker) == 1, f"marker not unique: {end_marker!r}"
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


class TestTeamDenLayoutStatic(unittest.TestCase):
    """Static invariants for index.html and team-den-layout.js."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = INDEX_HTML.read_bytes()
        cls.js_bytes = MODULE_JS.read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")

    def test_files_exist_and_use_lf_endings(self) -> None:
        self.assertTrue(MODULE_JS.is_file())
        self.assertTrue(INDEX_HTML.is_file())
        self.assertNotIn(b"\r\n", self.js_bytes, "team-den-layout.js must use LF endings")
        self.assertNotIn(b"\r\n", self.html_bytes, "index.html must use LF endings")

    def test_css_block_markers_and_placement(self) -> None:
        block = _extract_block(self.html, _MARKER_CSS, _MARKER_CSS_END)
        wp10_end = "/* --- End Full-Page Task Board Expand (wp-06a.10) --- */"
        self.assertIn(wp10_end, self.html)
        self.assertLess(self.html.index(wp10_end), self.html.index(_MARKER_CSS))
        self.assertLess(self.html.index(_MARKER_CSS_END), self.html.index("</style>"))

        # Classic-mode hiding for injected badges and density control
        self.assertIn(".td-user-avatar", block)
        self.assertIn(".td-origin-pill", block)
        self.assertIn(".td-density-toggle-btn", block)
        self.assertIn("display: none;", block)

        # 4-plane warm obsidian dark tokens
        for token in (
            "--td-rail: #120f0d;",
            "--td-sidebar: #1a1613;",
            "--td-canvas: #211c18;",
            "--td-elev: #2a241f;",
            "--td-elev-2: #332c26;",
            "--td-hover:",
            "--td-mention-bg:",
            "--td-quote-bg:",
        ):
            self.assertIn(token, block, f"Missing dark token: {token}")

        # Warm parchment light theme parity tokens
        self.assertIn('html[data-theme="light"][data-layout="team-den"]', block)
        self.assertIn('html[data-layout="team-den"] body.theme-light', block)
        for token in (
            "--td-rail: #e2d7c4;",
            "--td-sidebar: #ece3d4;",
            "--td-canvas: #faf6ee;",
            "--td-elev: #ffffff;",
            "--td-elev-2: #f1e9db;",
        ):
            self.assertIn(token, block, f"Missing light token: {token}")

        # Timeline, grouping, origin pill, and compact density rules
        self.assertIn('html[data-layout="team-den"] .thread-inner', block)
        self.assertIn('html[data-layout="team-den"] .msg-user:not(.msg-decision)', block)
        self.assertIn('html[data-layout="team-den"] .msg-user.msg-optimistic:not(.msg-decision)', block)
        self.assertIn('html[data-layout="team-den"] .msg-user.msg-decision', block)
        self.assertIn('data-team-grouped="1"', block)
        self.assertIn("attr(data-gutter-ts)", block)
        self.assertIn('html[data-layout="team-den"][data-density="compact"]', block)
        self.assertIn(".td-origin-pill.kind-bridge_dispatch", block)
        self.assertIn(".td-origin-pill.kind-beta_callback", block)
        self.assertIn(".td-origin-pill.kind-mention_consult", block)

    def test_classic_mode_css_isolation(self) -> None:
        block = _extract_block(self.html, _MARKER_CSS, _MARKER_CSS_END)
        # Strip comments and inspect top-level selectors inside the Team Den CSS block.
        no_comments = re.sub(r"/\*.*?\*/", "", block, flags=re.S)
        # Every selector that touches shared chat/shell elements must be scoped under data-layout="team-den"
        # (except compact toggle button styling inside .brand-actions / Classic hiding of .td-*).
        guarded_tokens = (
            ".thread-inner",
            ".msg-user",
            ".msg-assistant",
            ".msg-agent",
            ".msg-role",
            ".msg-avatar",
            ".project-rail",
            ".sidebar",
            ".main",
            ".thread-scroll",
        )
        for match in re.finditer(r"([^{}]+)\{[^{}]*\}", no_comments):
            selector = " ".join(match.group(1).split())
            if selector.startswith("@media"):
                continue
            for tok in guarded_tokens:
                if tok in selector:
                    for part in selector.split(","):
                        part = part.strip()
                        if tok in part:
                            self.assertIn(
                                'data-layout="team-den"',
                                part,
                                f"Unscoped rule leaks into Classic mode: {part}",
                            )

    def test_html_buttons_and_script_wiring(self) -> None:
        # Layout mode toggle in .brand-actions
        brand_start = self.html.index('<div class="brand-actions">')
        brand_end = self.html.index('<div class="nav-tabs"', brand_start)
        brand_html = self.html[brand_start:brand_end]
        self.assertIn('id="layoutModeToggleBtn"', brand_html)
        self.assertIn('aria-pressed="false"', brand_html)
        self.assertIn("<svg", brand_html)
        self.assertIn("Team Den", brand_html)

        # Density toggle in #threadHeader .header-right
        hdr_start = self.html.index('<div class="header-right">')
        hdr_end = self.html.index("</header>", hdr_start)
        hdr_html = self.html[hdr_start:hdr_end]
        self.assertIn('id="hdrLayoutDensityBtn"', hdr_html)
        self.assertIn('id="hdrDrawerBtn"', hdr_html)
        self.assertIn("td-density-toggle-btn", hdr_html)
        self.assertIn("Cozy", hdr_html)

        # Script tag directly after task-recovery-ui.js
        tr_tag = '<script src="/js/task-recovery-ui.js"></script>'
        td_tag = '<script src="/js/team-den-layout.js"></script>'
        self.assertIn(tr_tag, self.html)
        self.assertIn(td_tag, self.html)
        self.assertIn(f"{tr_tag}\n{td_tag}", self.html)

        # Pre-paint boot script reads both localStorage keys
        boot_script = _extract_inline_scripts(self.html)[0]
        self.assertIn("wolfeden_theme", boot_script)
        self.assertIn("wolfeden_layout_mode", boot_script)
        self.assertIn("wolfeden_layout_density", boot_script)
        self.assertIn('setAttribute("data-layout"', boot_script)
        self.assertIn('setAttribute("data-density"', boot_script)
        self.assertIn("layout-team-den", boot_script)
        self.assertIn("layout-density-compact", boot_script)

    def test_node_syntax_checks(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        proc = subprocess.run([node, "--check", str(MODULE_JS)], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

        scripts = _extract_inline_scripts(self.html)
        self.assertGreater(len(scripts), 0)
        with tempfile.TemporaryDirectory() as tmp:
            for idx, body in enumerate(scripts):
                p = pathlib.Path(tmp) / f"inline_{idx}.js"
                p.write_text(body, encoding="utf-8")
                res = subprocess.run([node, "--check", str(p)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"inline script #{idx} failed: {res.stderr or res.stdout}")


class TestTeamDenLayoutNodeRuntime(unittest.TestCase):
    """Pure JS helper and simulated-DOM controller verification in Node.js."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.node = shutil.which("node")
        if not cls.node:
            raise unittest.SkipTest("node is not installed")

    def _run_node(self, script: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            script_path = pathlib.Path(tmp) / "verify.js"
            script_path.write_text(script, encoding="utf-8")
            return subprocess.run(
                [self.node, str(script_path)],
                capture_output=True,
                text=True,
            )

    def test_pure_helpers_and_persistence(self) -> None:
        mod_path = MODULE_JS.as_posix()
        script = f"""
const assert = require("assert");
const td = require({mod_path!r});

// Constants
assert.strictEqual(td.LAYOUT_LS_KEY, "wolfeden_layout_mode");
assert.strictEqual(td.DENSITY_LS_KEY, "wolfeden_layout_density");
assert.strictEqual(td.MODES.CLASSIC, "classic");
assert.strictEqual(td.MODES.TEAM_DEN, "team-den");
assert.ok(Object.isFrozen(td.MODES));
assert.strictEqual(td.DENSITIES.COZY, "cozy");
assert.strictEqual(td.DENSITIES.COMPACT, "compact");
assert.ok(Object.isFrozen(td.DENSITIES));
assert.strictEqual(td.GROUP_WINDOW_MS, 7 * 60 * 1000);

// normalizeLayoutMode
for (const val of ["team-den", "teamden", "TEAM", "  Slack ", "Discord"]) {{
  assert.strictEqual(td.normalizeLayoutMode(val), "team-den", "alias failed: " + val);
}}
for (const val of ["", null, undefined, "classic", "bubbles", "unknown"]) {{
  assert.strictEqual(td.normalizeLayoutMode(val), "classic", "fallback failed: " + val);
}}

// normalizeDensity
assert.strictEqual(td.normalizeDensity("compact"), "compact");
assert.strictEqual(td.normalizeDensity(" COMPACT "), "compact");
assert.strictEqual(td.normalizeDensity("cozy"), "cozy");
assert.strictEqual(td.normalizeDensity(null), "cozy");
assert.strictEqual(td.normalizeDensity("dense"), "cozy");

// localStorage persistence (normal + broken private mode)
function makeStore() {{
  const map = Object.create(null);
  return {{
    map,
    getItem(k) {{ return Object.prototype.hasOwnProperty.call(map, k) ? map[k] : null; }},
    setItem(k, v) {{ map[k] = String(v); }},
  }};
}}
const store = makeStore();
assert.strictEqual(td.readLayoutMode(store), "classic");
assert.strictEqual(td.readDensity(store), "cozy");
assert.strictEqual(td.writeLayoutMode("slack", store), true);
assert.strictEqual(store.map[td.LAYOUT_LS_KEY], "team-den");
assert.strictEqual(td.readLayoutMode(store), "team-den");
assert.strictEqual(td.writeDensity("compact", store), true);
assert.strictEqual(store.map[td.DENSITY_LS_KEY], "compact");
assert.strictEqual(td.readDensity(store), "compact");

const throwingStore = {{
  getItem() {{ throw new Error("blocked"); }},
  setItem() {{ throw new Error("quota"); }},
}};
assert.strictEqual(td.readLayoutMode(throwingStore), "classic");
assert.strictEqual(td.writeLayoutMode("team-den", throwingStore), false);
assert.strictEqual(td.readDensity(throwingStore), "cozy");
assert.strictEqual(td.writeDensity("compact", throwingStore), false);
assert.strictEqual(td.readLayoutMode(null), "classic");
assert.strictEqual(td.writeLayoutMode("team-den", null), false);

// formatCasualOriginLabel
assert.strictEqual(td.formatCasualOriginLabel("@torin · wolfepack · Bridge", "bridge_dispatch"), "from #wolfepack");
assert.strictEqual(td.formatCasualOriginLabel("@torin · origin: halo · Bridge Reply", "bridge_reply"), "from #halo");
assert.strictEqual(td.formatCasualOriginLabel("@torin · Bridge", "bridge_dispatch"), "from Bridge");
assert.strictEqual(td.formatCasualOriginLabel("Callback · done", "beta_callback"), "Pup update");
assert.strictEqual(td.formatCasualOriginLabel("@beta-1 · Callback · done · 14s", "beta_callback"), "Pup update");
assert.strictEqual(td.formatCasualOriginLabel("@aria · Mention", "mention_consult"), "Mention");
assert.strictEqual(td.formatCasualOriginLabel("", "bridge_reply"), "from Bridge");
assert.strictEqual(td.formatCasualOriginLabel("", "beta_callback"), "Pup update");
assert.strictEqual(td.formatCasualOriginLabel("", "mention_consult"), "Mention");
assert.strictEqual(td.formatCasualOriginLabel("", "agent"), "Agent");

// parseTimestampMs
const t1 = td.parseTimestampMs("10:00 AM");
const t2 = td.parseTimestampMs("10:07 AM");
const t3 = td.parseTimestampMs("10:08 AM");
assert.strictEqual(t2 - t1, 7 * 60 * 1000);
assert.strictEqual(t3 - t1, 8 * 60 * 1000);
assert.strictEqual(td.parseTimestampMs("12:00 AM"), 0);
assert.strictEqual(td.parseTimestampMs("12:00 PM"), 12 * 3600 * 1000);
assert.strictEqual(td.parseTimestampMs("14:30"), 14.5 * 3600 * 1000);
assert.ok(Number.isNaN(td.parseTimestampMs("not-a-time")));

// classifyMessageNode
function makeClassNode(classes, attrs, childrenMap) {{
  const set = new Set(classes);
  return {{
    nodeType: 1,
    classList: {{ contains: (c) => set.has(c) }},
    getAttribute: (k) => (attrs && Object.prototype.hasOwnProperty.call(attrs, k) ? attrs[k] : null),
    querySelector: (sel) => (childrenMap && childrenMap[sel]) || null,
  }};
}}

const userNode = makeClassNode(["msg-user"]);
assert.deepStrictEqual(td.classifyMessageNode(userNode), {{
  groupable: true, senderKey: "user:you", kind: "user", isDecision: false, isOptimistic: false
}});

const optUserNode = makeClassNode(["msg-user", "msg-optimistic"]);
assert.deepStrictEqual(td.classifyMessageNode(optUserNode), {{
  groupable: true, senderKey: "user:you", kind: "user", isDecision: false, isOptimistic: true
}});

const decisionNode = makeClassNode(["msg-user", "msg-decision"]);
assert.deepStrictEqual(td.classifyMessageNode(decisionNode), {{
  groupable: false, senderKey: "decision", kind: "decision", isDecision: true, isOptimistic: false
}});

const asstNode = makeClassNode(["msg-assistant"], {{}}, {{ ".msg-sender-name": {{ textContent: "Claude Opus" }} }});
assert.deepStrictEqual(td.classifyMessageNode(asstNode), {{
  groupable: true, senderKey: "assistant:claude opus", kind: "assistant", isDecision: false, isOptimistic: false
}});

const agentNode = makeClassNode(
  ["msg-agent", "kind-bridge_dispatch"],
  {{ "data-sender-kind": "bridge_dispatch" }},
  {{
    ".msg-sender-name": {{ textContent: "Torin" }},
    ".msg-agent-meta": {{ textContent: "@torin · wolfepack · Bridge" }},
  }}
);
assert.deepStrictEqual(td.classifyMessageNode(agentNode), {{
  groupable: true,
  senderKey: "agent:bridge_dispatch:torin",
  kind: "agent",
  senderKind: "bridge_dispatch",
  project: "wolfepack",
  isDecision: false,
  isOptimistic: false,
}});

for (const cls of ["work-group", "sys-result", "skipped-banner", "empty-state"]) {{
  const res = td.classifyMessageNode(makeClassNode([cls]));
  assert.strictEqual(res.groupable, false, cls + " must break grouping");
}}
assert.strictEqual(td.classifyMessageNode(null).groupable, false);

// computeGroupingIndices
const base = 1000000;
const entries = [
  {{ groupable: true, senderKey: "user:you", tsMs: base }},
  {{ groupable: true, senderKey: "user:you", tsMs: base + 7 * 60 * 1000 }}, // exact 7m -> grouped
  {{ groupable: true, senderKey: "user:you", tsMs: base + 14 * 60 * 1000 + 1 }}, // 7m+1ms -> split
  {{ groupable: false, senderKey: "", tsMs: NaN }}, // work-group break
  {{ groupable: true, senderKey: "user:you", tsMs: base + 14 * 60 * 1000 + 500 }}, // after break -> false
  {{ groupable: true, senderKey: "assistant:sable", tsMs: base + 15 * 60 * 1000 }},
  {{ groupable: true, senderKey: "assistant:sable", tsMs: NaN }}, // missing ts -> grouped
  {{ groupable: true, senderKey: "agent:bridge_dispatch:torin", project: "wolfepack", tsMs: base + 16 * 60 * 1000 }},
  {{ groupable: true, senderKey: "agent:bridge_dispatch:torin", project: "otherproj", tsMs: base + 16 * 60 * 1000 + 1000 }}, // project change -> split
];
assert.deepStrictEqual(td.computeGroupingIndices(entries), [
  false, true, false, false, false, false, true, false, false
]);
assert.deepStrictEqual(td.computeGroupingIndices([]), []);
assert.deepStrictEqual(td.computeGroupingIndices(null), []);

console.log("PURE_HELPERS_OK");
"""
        res = self._run_node(script)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("PURE_HELPERS_OK", res.stdout)

    def test_prepaint_boot_script(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        boot_script = _extract_inline_scripts(html)[0]
        script = f"""
const assert = require("assert");
const vm = require("vm");

function runBoot(initialStore, shouldThrow) {{
  const attrs = {{}};
  const classes = new Set();
  const metaAttrs = {{}};
  const doc = {{
    documentElement: {{
      setAttribute(k, v) {{ attrs[k] = v; }},
      getAttribute(k) {{ return attrs[k]; }},
      classList: {{
        add(c) {{ classes.add(c); }},
        contains(c) {{ return classes.has(c); }},
      }},
    }},
    querySelector(sel) {{
      if (sel === 'meta[name="theme-color"]') {{
        return {{ setAttribute(k, v) {{ metaAttrs[k] = v; }} }};
      }}
      return null;
    }},
  }};
  const ls = shouldThrow
    ? {{ getItem() {{ throw new Error("private mode"); }} }}
    : {{ getItem(k) {{ return Object.prototype.hasOwnProperty.call(initialStore, k) ? initialStore[k] : null; }} }};
  vm.runInNewContext({boot_script!r}, {{ document: doc, localStorage: ls }});
  return {{ attrs, classes: Array.from(classes).sort(), metaAttrs }};
}}

const def = runBoot({{}}, false);
assert.strictEqual(def.attrs["data-theme"], "dark");
assert.strictEqual(def.attrs["data-layout"], "classic");
assert.strictEqual(def.attrs["data-density"], "cozy");
assert.deepStrictEqual(def.classes, []);

const saved = runBoot({{
  wolfeden_theme: "light",
  wolfeden_layout_mode: "slack",
  wolfeden_layout_density: "compact",
}}, false);
assert.strictEqual(saved.attrs["data-theme"], "light");
assert.strictEqual(saved.attrs["data-layout"], "team-den");
assert.strictEqual(saved.attrs["data-density"], "compact");
assert.deepStrictEqual(saved.classes, ["layout-density-compact", "layout-team-den", "theme-light"]);

const broken = runBoot({{}}, true);
assert.strictEqual(broken.attrs["data-layout"], "classic");
assert.strictEqual(broken.attrs["data-density"], "cozy");

console.log("PREPAINT_OK");
"""
        res = self._run_node(script)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("PREPAINT_OK", res.stdout)

    def test_simulated_dom_controller_lifecycle(self) -> None:
        mod_path = MODULE_JS.as_posix()
        script = f"""
const assert = require("assert");
const td = require({mod_path!r});

function makeClassList() {{
  const set = new Set();
  return {{
    add: (c) => set.add(c),
    remove: (c) => set.delete(c),
    contains: (c) => set.has(c),
    toggle: (c, force) => {{
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      return next;
    }},
    _set: set,
  }};
}}

function makeEl(tag, className, attrs, text) {{
  const cl = makeClassList();
  String(className || "").split(/\\s+/).filter(Boolean).forEach((c) => cl.add(c));
  const attrMap = Object.assign({{}}, attrs || {{}});
  const listeners = {{}};
  const el = {{
    nodeType: 1,
    tagName: String(tag || "DIV").toUpperCase(),
    get className() {{ return Array.from(cl._set).join(" "); }},
    set className(v) {{
      cl._set.clear();
      String(v || "").split(/\\s+/).filter(Boolean).forEach((c) => cl.add(c));
    }},
    classList: cl,
    children: [],
    parentNode: null,
    textContent: text || "",
    setAttribute(k, v) {{ attrMap[k] = String(v); }},
    getAttribute(k) {{ return Object.prototype.hasOwnProperty.call(attrMap, k) ? attrMap[k] : null; }},
    removeAttribute(k) {{ delete attrMap[k]; }},
    appendChild(child) {{
      child.parentNode = el;
      el.children.push(child);
      return child;
    }},
    insertBefore(child, ref) {{
      const idx = el.children.indexOf(ref);
      child.parentNode = el;
      if (idx === -1) el.children.push(child);
      else el.children.splice(idx, 0, child);
      return child;
    }},
    addEventListener(type, fn) {{
      if (!listeners[type]) listeners[type] = [];
      listeners[type].push(fn);
    }},
    click() {{
      (listeners.click || []).forEach((fn) => fn({{ type: "click" }}));
    }},
    listenerCount(type) {{
      return (listeners[type] || []).length;
    }},
    querySelector(sel) {{
      const matchClass = sel.startsWith(".") ? sel.slice(1) : null;
      function walk(node) {{
        for (const ch of node.children) {{
          if (matchClass && ch.classList.contains(matchClass)) return ch;
          const nested = walk(ch);
          if (nested) return nested;
        }}
        return null;
      }}
      return walk(el);
    }},
    querySelectorAll(sel) {{
      const matchClass = sel.startsWith(".") ? sel.slice(1) : null;
      const out = [];
      function walk(node) {{
        for (const ch of node.children) {{
          if (matchClass && ch.classList.contains(matchClass)) out.push(ch);
          walk(ch);
        }}
      }}
      walk(el);
      return out;
    }},
  }};
  return el;
}}

function makeMsg(classes, senderName, tsText, opts) {{
  const o = opts || {{}};
  const root = makeEl("div", classes, o.attrs);
  const role = makeEl("div", "msg-role");
  const left = makeEl("span", "msg-role-left");
  if (o.hasAvatar) {{
    left.appendChild(makeEl("span", "msg-avatar", {{}}, "A"));
  }}
  left.appendChild(makeEl("span", "msg-sender-name", {{}}, senderName));
  if (o.metaText) {{
    left.appendChild(makeEl("span", "msg-agent-meta", {{}}, o.metaText));
  }}
  const right = makeEl("span", "msg-role-right");
  right.appendChild(makeEl("span", "ts", {{}}, tsText));
  role.appendChild(left);
  role.appendChild(right);
  root.appendChild(role);
  return root;
}}

const html = makeEl("html");
const body = makeEl("body");
const threadInner = makeEl("div", "thread-inner", {{ id: "threadInner" }});

const m1 = makeMsg("msg-user", "You", "10:00 AM");
const m2 = makeMsg("msg-user", "You", "10:02 AM");
const m3 = makeMsg("msg-user msg-decision", "You", "10:03 AM");
const m4 = makeMsg("msg-agent kind-bridge_dispatch", "Torin", "10:04 AM", {{
  hasAvatar: true,
  metaText: "@torin · wolfepack · Bridge",
  attrs: {{ "data-sender-kind": "bridge_dispatch" }},
}});
const m5 = makeMsg("msg-assistant", "Sable", "10:05 AM", {{ hasAvatar: true }});
const m6 = makeMsg("msg-assistant", "Sable", "10:08 AM", {{ hasAvatar: true }});
const mWork = makeEl("div", "work-group");
const m7 = makeMsg("msg-assistant", "Sable", "10:09 AM", {{ hasAvatar: true }});

[m1, m2, m3, m4, m5, m6, mWork, m7].forEach((m) => threadInner.appendChild(m));

const modeBtn = makeEl("button", "btn-icon layout-mode-toggle-btn", {{ id: "layoutModeToggleBtn", "aria-pressed": "false" }});
const modeLabel = makeEl("span", "layout-mode-label", {{}}, "Team Den");
modeBtn.appendChild(modeLabel);

const densityBtn = makeEl("button", "btn-ghost td-density-toggle-btn", {{ id: "hdrLayoutDensityBtn", "aria-pressed": "false" }});
const densityLabel = makeEl("span", "td-density-label", {{}}, "Cozy");
densityBtn.appendChild(densityLabel);

const byId = {{
  layoutModeToggleBtn: modeBtn,
  hdrLayoutDensityBtn: densityBtn,
  threadInner: threadInner,
}};

const doc = {{
  documentElement: html,
  body: body,
  getElementById: (id) => byId[id] || null,
  createElement: (tag) => makeEl(tag),
}};

const storeMap = Object.create(null);
const store = {{
  getItem: (k) => (Object.prototype.hasOwnProperty.call(storeMap, k) ? storeMap[k] : null),
  setItem: (k, v) => {{ storeMap[k] = String(v); }},
}};

let observerCb = null;
let rafQueue = [];
class FakeMutationObserver {{
  constructor(cb) {{ observerCb = cb; }}
  observe(target, opts) {{
    assert.strictEqual(target, threadInner);
    assert.strictEqual(opts.childList, true);
    assert.strictEqual(opts.subtree, true);
    assert.strictEqual(opts.attributes, true);
    assert.deepStrictEqual(opts.attributeFilter, ["data-optimistic-status"]);
  }}
  disconnect() {{}}
}}

const win = {{
  localStorage: store,
  MutationObserver: FakeMutationObserver,
  requestAnimationFrame: (fn) => {{ rafQueue.push(fn); return rafQueue.length; }},
  setTimeout: (fn) => {{ fn(); return 1; }},
}};

// Init twice -> idempotent listener binding
td.initTeamDenLayout(doc, win);
td.initTeamDenLayout(doc, win);
assert.strictEqual(modeBtn.listenerCount("click"), 1);
assert.strictEqual(densityBtn.listenerCount("click"), 1);

// Starts in Classic / Cozy
assert.strictEqual(html.getAttribute("data-layout"), "classic");
assert.strictEqual(html.getAttribute("data-density"), "cozy");
assert.strictEqual(html.classList.contains("layout-team-den"), false);
assert.strictEqual(body.classList.contains("layout-team-den"), false);
assert.strictEqual(modeBtn.getAttribute("aria-pressed"), "false");
assert.strictEqual(m1.querySelectorAll(".td-user-avatar").length, 0);
assert.strictEqual(m2.getAttribute("data-team-grouped"), null);

// Toggle -> Team Den
modeBtn.click();
assert.strictEqual(html.getAttribute("data-layout"), "team-den");
assert.strictEqual(html.classList.contains("layout-team-den"), true);
assert.strictEqual(body.classList.contains("layout-team-den"), true);
assert.strictEqual(storeMap[td.LAYOUT_LS_KEY], "team-den");
assert.strictEqual(modeBtn.getAttribute("aria-pressed"), "true");
assert.strictEqual(modeLabel.textContent, "Classic");

// Verify avatars, origin pills, grouping, gutter timestamps
assert.strictEqual(m1.querySelectorAll(".td-user-avatar").length, 1);
assert.strictEqual(m1.querySelector(".td-user-avatar").textContent, "Y");
assert.strictEqual(m2.querySelectorAll(".td-user-avatar").length, 1);
assert.strictEqual(m3.querySelectorAll(".td-user-avatar").length, 0); // decision untouched
assert.strictEqual(m1.getAttribute("data-team-grouped"), null);
assert.strictEqual(m2.getAttribute("data-team-grouped"), "1");
assert.strictEqual(m2.getAttribute("data-gutter-ts"), "10:02 AM");
assert.strictEqual(m3.getAttribute("data-team-grouped"), null);
assert.strictEqual(m4.querySelectorAll(".td-origin-pill").length, 1);
assert.strictEqual(m4.querySelector(".td-origin-pill").textContent, "from #wolfepack");
assert.strictEqual(m5.getAttribute("data-team-grouped"), null);
assert.strictEqual(m6.getAttribute("data-team-grouped"), "1");
assert.strictEqual(m7.getAttribute("data-team-grouped"), null); // broken by work-group

// Idempotence: repeated calls never duplicate injected badges
td.enhanceThreadTimeline(doc);
td.enhanceThreadTimeline(doc);
assert.strictEqual(m1.querySelectorAll(".td-user-avatar").length, 1);
assert.strictEqual(m4.querySelectorAll(".td-origin-pill").length, 1);

// MutationObserver handles streamed messages
const m8 = makeMsg("msg-assistant", "Sable", "10:11 AM", {{ hasAvatar: true }});
threadInner.appendChild(m8);
assert.ok(typeof observerCb === "function");
observerCb([]);
while (rafQueue.length) rafQueue.shift()();
assert.strictEqual(m8.getAttribute("data-team-grouped"), "1");
assert.strictEqual(m8.getAttribute("data-gutter-ts"), "10:11 AM");

// Toggle density -> Compact -> Cozy
densityBtn.click();
assert.strictEqual(html.getAttribute("data-density"), "compact");
assert.strictEqual(html.classList.contains("layout-density-compact"), true);
assert.strictEqual(body.classList.contains("layout-density-compact"), true);
assert.strictEqual(densityBtn.getAttribute("aria-pressed"), "true");
assert.strictEqual(densityLabel.textContent, "Compact");
assert.strictEqual(storeMap[td.DENSITY_LS_KEY], "compact");

densityBtn.click();
assert.strictEqual(html.getAttribute("data-density"), "cozy");
assert.strictEqual(html.classList.contains("layout-density-compact"), false);
assert.strictEqual(body.classList.contains("layout-density-compact"), false);
assert.strictEqual(densityBtn.getAttribute("aria-pressed"), "false");
assert.strictEqual(densityLabel.textContent, "Cozy");

// Toggle back -> Classic cleans grouping attributes and shell classes
modeBtn.click();
assert.strictEqual(html.getAttribute("data-layout"), "classic");
assert.strictEqual(html.classList.contains("layout-team-den"), false);
assert.strictEqual(body.classList.contains("layout-team-den"), false);
assert.strictEqual(modeBtn.getAttribute("aria-pressed"), "false");
assert.strictEqual(modeLabel.textContent, "Team Den");
assert.strictEqual(m2.getAttribute("data-team-grouped"), null);
assert.strictEqual(m2.getAttribute("data-gutter-ts"), null);
assert.strictEqual(m6.getAttribute("data-team-grouped"), null);
assert.strictEqual(m8.getAttribute("data-team-grouped"), null);

console.log("CONTROLLER_OK");
"""
        res = self._run_node(script)
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("CONTROLLER_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
