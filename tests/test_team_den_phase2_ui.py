#!/usr/bin/env python3
"""Hermetic tests for Team Den Layout Mode Phase 2 (Bead wp-06a.15).

Verifies:
1. Static invariants in packages/wolfeden/index.html and
   packages/wolfeden/js/team-den-phase2.js (markers, Classic-mode isolation,
   LF endings, preserved #hearthCard / #cockpitHealthStrip / #pulsePillBtn /
   5 Classic data-dtab tabs, Dark + Warm Parchment Light parity, and node --check).
2. Pure JS helpers in packages/wolfeden/js/team-den-phase2.js via Node.js
   (presence classification, monogram extraction, sidebar grouping, unified
   header Health+Pulse summary, Pack Roster data + Basalt 2B/2R fallback,
   and XSS-safe HTML rendering).
3. Simulated-DOM controller behavior via Node.js (Hub shortcuts navigation +
   badge mirroring, Channels + Team Direct sidebar grouping with preserved
   click listeners and live presence rings, Cockpit+Pulse popover open/Escape/
   outside-click close, dynamic Pack Roster drawer tab + Basalt 2B/2R meter +
   Classic tab interop, and complete cleanup when toggling back to Classic).

100% hermetic: installs tests._isolation sandbox and runs Node in throwaway
temp files without touching live WolfeDen state.
"""

from __future__ import annotations

import json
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
MODULE_JS = WOLFEDEN_DIR / "js" / "team-den-phase2.js"
CHANNELS_CSS = WOLFEDEN_DIR / "css" / "team-den-channels.css"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

_MARKER_CSS = "/* --- Team Den Layout Mode Phase 2 (wp-06a.15) --- */"
_MARKER_CSS_END = "/* --- End Team Den Layout Mode Phase 2 (wp-06a.15) --- */"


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


class TestTeamDenPhase2Static(unittest.TestCase):
    """Static invariants for index.html and team-den-phase2.js."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = INDEX_HTML.read_bytes()
        cls.js_bytes = MODULE_JS.read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")
        # wp-m2a.6 Monolith Freeze extraction: the Team Den channels rules moved
        # verbatim to css/team-den-channels.css (linked once from index.html).
        cls.channels_css = CHANNELS_CSS.read_text(encoding="utf-8")

    def test_files_exist_and_use_lf_endings(self) -> None:
        self.assertTrue(MODULE_JS.is_file())
        self.assertTrue(INDEX_HTML.is_file())
        self.assertNotIn(b"\r\n", self.js_bytes, "team-den-phase2.js must use LF endings")
        self.assertNotIn(b"\r\n", self.html_bytes, "index.html must use LF endings")

    def test_css_markers_classic_isolation_and_theme_parity(self) -> None:
        block = _extract_block(self.html, _MARKER_CSS, _MARKER_CSS_END)
        # The .sidebar-hearth Phase 2 rule moved verbatim to
        # css/team-den-channels.css; read it alongside the inline block.
        block += "\n" + self.channels_css
        p1_end = "/* --- End Team Den Layout Mode Phase 1 (wp-06a.14) --- */"
        self.assertIn(p1_end, self.html)
        self.assertLess(self.html.index(p1_end), self.html.index(_MARKER_CSS))
        self.assertLess(self.html.index(_MARKER_CSS_END), self.html.index("</style>"))

        # Classic-mode isolation for all Phase 2 surfaces
        for sel in (
            ".td-hub-shortcuts",
            ".td-hdr-health-pill",
            ".td-hdr-roster-btn",
            ".td-drawer-roster-tab",
            ".td-drawer-roster-body",
            ".td-avatar-wrap",
            ".td-sidebar-section-hdr",
        ):
            self.assertIn(sel, block, f"Missing Classic-isolation selector: {sel}")
        self.assertIn("display: none;", block)

        # Team Den scoped selectors for all 4 Phase 2 deliverables
        for sel in (
            'html[data-layout="team-den"] .td-hub-shortcuts',
            'html[data-layout="team-den"] .td-presence-ring.state-working',
            'html[data-layout="team-den"] .sidebar-hearth',
            'html[data-layout="team-den"] #threadHeader.header',
            'html[data-layout="team-den"] #cockpitHealthStrip.td-cockpit-popover-open',
            'html[data-layout="team-den"] .td-roster-basalt-card',
            'html[data-theme="light"][data-layout="team-den"]',
            'html[data-layout="team-den"] body.theme-light',
            "prefers-reduced-motion: reduce",
        ):
            self.assertIn(sel, block, f"Missing Phase 2 CSS rule: {sel}")

    def test_markup_hooks_and_classic_preservations(self) -> None:
        # New hidden-in-Classic markup hooks
        for hook in (
            'id="tdHubShortcuts"',
            'data-td-hub="inbox"',
            'data-td-hub="tasks"',
            'data-td-hub="fleet"',
            'data-td-hub="settings"',
            'id="tdHeaderHealthPill"',
            'id="tdHeaderHealthLabel"',
            'id="tdHdrRosterBtn"',
            'id="tdHdrRosterBadge"',
            '<script src="/js/team-den-phase2.js"></script>',
            "window._wolfedenTeamDenBridge",
            "WolfeDenTeamDenPhase2.onSidebarRendered",
        ):
            self.assertIn(hook, self.html, f"Missing Phase 2 hook: {hook}")

        # Classic hooks remain intact and un-mutated (Council moved into + New menu)
        for classic_hook in (
            'id="hearthCard"',
            'href="/guide"',
            'href="/about"',
            'id="newMenuCouncilBtn"',
            'id="sidebarThemeToggle"',
            'id="cockpitHealthStrip"',
            'id="pulsePillBtn"',
            'id="navTabs"',
        ):
            self.assertIn(classic_hook, self.html, f"Classic hook missing: {classic_hook}")

        # Classic #sideDrawer keeps exactly 5 data-dtab= attributes (test_right_side_panel invariant)
        drawer_start = self.html.index('<aside class="side-drawer" id="sideDrawer"')
        drawer_end = self.html.index("</aside>", drawer_start)
        drawer_slice = self.html[drawer_start:drawer_end]
        self.assertEqual(drawer_slice.count("data-dtab="), 5)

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


class TestTeamDenPhase2PureHelpers(unittest.TestCase):
    """Pure JS helper unit tests via Node.js."""

    def test_pure_helpers_and_roster_html(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
const api = require({mod_path});
const now = Date.UTC(2026, 11, 22, 10, 0, 0);

const presences = {{
  running: api.classifyPresenceState({{ status: "running", role: "pup" }}, now),
  blocked: api.classifyPresenceState({{ status: "blocked", role: "beta" }}, now),
  alphaDone: api.classifyPresenceState({{ status: "done", role: "alpha", updated_at: "2026-12-20T00:00:00Z" }}, now),
  recentPup: api.classifyPresenceState({{ status: "done", role: "pup", updated_at: "2026-12-22T09:45:00Z" }}, now),
  stalePup: api.classifyPresenceState({{ status: "done", role: "pup", updated_at: "2026-12-22T06:00:00Z" }}, now),
  archived: api.classifyPresenceState({{ status: "running", role: "alpha", archived: true }}, now),
}};

const monograms = {{
  sable: api.computeMonogram("🐩 Sable · UI/UX"),
  torin: api.computeMonogram("Torin Ops"),
  wolfeden: api.computeMonogram("WolfeDen"),
  single: api.computeMonogram("X"),
  empty: api.computeMonogram(""),
}};

const sessions = [
  {{ id: "a1", role: "alpha", status: "running", title: "🐩 Sable · UI/UX", model: "antigravity-pro", updated_at: "2026-12-22T09:59:00Z", status_preview: "Building Phase 2" }},
  {{ id: "a2", role: "alpha", status: "done", title: "Torin · Platform", model: "antigravity-pro", updated_at: "2026-12-22T09:50:00Z" }},
  {{ id: "p1", role: "pup", parent_id: "a1", status: "running", title: "Team Den Phase 2 Pup", model: "local-basalt", updated_at: "2026-12-22T09:59:30Z" }},
  {{ id: "r1", role: "reviewer", parent_id: "a2", status: "running", title: "Routine Diff Reviewer", model: "local-basalt", updated_at: "2026-12-22T09:58:00Z" }},
  {{ id: "b1", role: "beta", parent_id: "a2", status: "blocked", title: "<script>alert(1)</script> Beta", model: "helium", updated_at: "2026-12-22T09:57:00Z", blocker_summary: "Needs <design> ok" }},
  {{ id: "p2", role: "pup", parent_id: "a1", status: "done", title: "Old Pup", model: "local-basalt", updated_at: "2026-12-22T05:00:00Z" }},
];
const councils = [
  {{ id: "c1", topic: "Release Planning", status: "done", updated_at: "2026-12-22T09:55:00Z" }},
  {{ id: "c2", topic: "Old Council", status: "done", archived: true, updated_at: "2026-12-22T09:00:00Z" }},
];

const grouped = api.groupSidebarItems(sessions, councils, {{ nowMs: now }});

const healthOk = api.computeHeaderHealthSummary(
  {{ badgeText: "Healthy", badgeClass: "cockpit-badge healthy", runningCount: 3, blockedCount: 0, approvalsCount: 0 }},
  {{ label: "Pulse", driftText: "clean", phaseClass: "pulse-pill phase-sprint" }}
);
const healthWarn = api.computeHeaderHealthSummary(
  {{ badgeText: "Healthy", badgeClass: "cockpit-badge healthy", runningCount: 2, blockedCount: 0, approvalsCount: 0 }},
  {{ label: "Pulse 3m", driftText: "2 commits", phaseClass: "pulse-pill phase-wind-down" }}
);
const healthDanger = api.computeHeaderHealthSummary(
  {{ badgeText: "Blocked", badgeClass: "cockpit-badge degraded", runningCount: 1, blockedCount: 2, approvalsCount: 0 }},
  {{ label: "Pulse", driftText: "clean", phaseClass: "pulse-pill phase-sprint" }}
);

const rosterFallback = api.buildPackRosterData(sessions, null, {{ nowMs: now, activeId: "a1" }});
const rosterWithSnap = api.buildPackRosterData(sessions, {{
  policy: {{ max_basalt_builders: 2, max_basalt_reviewers: 2, max_total_active_agents: 10 }},
  seats: {{ active_total: 9, active_reviewers: 2 }},
  workers: {{ basalt_builders_active: 1, basalt_reviewers_active: 2 }},
  local_engine: {{ active_engine: "basalt" }},
}}, {{ nowMs: now, activeId: "a1" }});

const rosterHtml = api.renderPackRosterHtml(rosterWithSnap);

console.log(JSON.stringify({{
  presences,
  monograms,
  channelsCount: grouped.channels.length,
  directCount: grouped.direct.length,
  nestedA1Count: (grouped.nestedByParent.a1 || []).length,
  healthOk,
  healthWarn,
  healthDanger,
  rosterFallback,
  rosterWithSnap,
  rosterHtmlHasEscapedScript: rosterHtml.indexOf("&lt;script&gt;alert(1)&lt;/script&gt;") !== -1,
  rosterHtmlHasRawScript: rosterHtml.indexOf("<script>") !== -1,
  rosterHtmlHasBasalt: rosterHtml.indexOf("Basalt 2B / 2R GPU") !== -1,
  rosterHtmlHasBuilders: rosterHtml.indexOf("1 / 2") !== -1,
  rosterHtmlHasReviewers: rosterHtml.indexOf("2 / 2") !== -1,
}}));
"""
        res = _run_node(script)
        self.assertEqual(res["presences"]["running"], "working")
        self.assertEqual(res["presences"]["blocked"], "blocked")
        self.assertEqual(res["presences"]["alphaDone"], "online")
        self.assertEqual(res["presences"]["recentPup"], "online")
        self.assertEqual(res["presences"]["stalePup"], "idle")
        self.assertEqual(res["presences"]["archived"], "idle")

        self.assertEqual(res["monograms"]["sable"], "SA")
        self.assertEqual(res["monograms"]["torin"], "TO")
        self.assertEqual(res["monograms"]["wolfeden"], "WD")
        self.assertEqual(res["monograms"]["single"], "X")
        self.assertEqual(res["monograms"]["empty"], "?")

        self.assertEqual(res["channelsCount"], 1)
        self.assertEqual(res["directCount"], 2)
        self.assertEqual(res["nestedA1Count"], 2)

        self.assertEqual(res["healthOk"]["tone"], "healthy")
        self.assertIn("3 active", res["healthOk"]["text"])
        self.assertEqual(res["healthWarn"]["tone"], "warn")
        self.assertEqual(res["healthDanger"]["tone"], "danger")
        self.assertIn("2 Blocked", res["healthDanger"]["text"])

        # Fallback derives Basalt 2B/2R directly from sessions when snapshot is null
        self.assertEqual(res["rosterFallback"]["basalt"]["buildersUsed"], 1)
        self.assertEqual(res["rosterFallback"]["basalt"]["reviewersUsed"], 1)
        self.assertEqual(res["rosterFallback"]["restingCount"], 1)

        # Live snapshot overrides cleanly
        self.assertEqual(res["rosterWithSnap"]["basalt"]["buildersUsed"], 1)
        self.assertEqual(res["rosterWithSnap"]["basalt"]["reviewersUsed"], 2)
        self.assertEqual(res["rosterWithSnap"]["basalt"]["totalActive"], 9)
        self.assertEqual(len(res["rosterWithSnap"]["alphas"]), 2)
        self.assertEqual(len(res["rosterWithSnap"]["workers"]), 3)

        # XSS-safe HTML output
        self.assertTrue(res["rosterHtmlHasEscapedScript"])
        self.assertFalse(res["rosterHtmlHasRawScript"])
        self.assertTrue(res["rosterHtmlHasBasalt"])
        self.assertTrue(res["rosterHtmlHasBuilders"])
        self.assertTrue(res["rosterHtmlHasReviewers"])


class TestTeamDenPhase2DomController(unittest.TestCase):
    """Simulated-DOM controller tests via Node.js."""

    def test_sidebar_popover_roster_and_classic_cleanup(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
const api = require({mod_path});

function makeClassList(el) {{
  const set = new Set();
  return {{
    add() {{ for (const c of arguments) if (c) set.add(c); el._syncCls(); }},
    remove() {{ for (const c of arguments) set.delete(c); el._syncCls(); }},
    contains(c) {{ return set.has(c); }},
    toggle(c, force) {{
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      el._syncCls();
      return next;
    }},
    _set: set,
  }};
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
    _syncCls() {{}},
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
      if (child._isFrag) {{
        for (const c of child.children.slice()) this.appendChild(c);
        return child;
      }}
      if (child.parentNode && child.parentNode.children) {{
        const idx = child.parentNode.children.indexOf(child);
        if (idx !== -1) child.parentNode.children.splice(idx, 1);
      }}
      child.parentNode = this;
      this.children.push(child);
      return child;
    }},
    insertBefore(child, ref) {{
      if (!ref) return this.appendChild(child);
      if (child.parentNode && child.parentNode.children) {{
        const old = child.parentNode.children.indexOf(child);
        if (old !== -1) child.parentNode.children.splice(old, 1);
      }}
      const idx = this.children.indexOf(ref);
      child.parentNode = this;
      if (idx === -1) this.children.push(child);
      else this.children.splice(idx, 0, child);
      return child;
    }},
    removeChild(child) {{
      const idx = this.children.indexOf(child);
      if (idx !== -1) {{ this.children.splice(idx, 1); child.parentNode = null; }}
      return child;
    }},
    replaceChildren(node) {{
      this.children = [];
      if (node) this.appendChild(node);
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
    contains(other) {{
      let cur = other;
      while (cur) {{ if (cur === this) return true; cur = cur.parentNode; }}
      return false;
    }},
    closest(sel) {{
      let cur = this;
      while (cur) {{
        if (matches(cur, sel)) return cur;
        cur = cur.parentNode;
      }}
      return null;
    }},
    querySelector(sel) {{ return queryAll(this, sel)[0] || null; }},
    querySelectorAll(sel) {{ return queryAll(this, sel); }},
  }};
  el.classList = makeClassList(el);
  return el;
}}

function matches(el, sel) {{
  if (!el || !sel) return false;
  const s = sel.trim();
  if (s.startsWith(".")) {{
    const m = s.match(/^\\.([a-zA-Z0-9_-]+)\\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\\]$/);
    if (m) return el.classList.contains(m[1]) && (m[3] !== undefined ? el.getAttribute(m[2]) === m[3] : el.getAttribute(m[2]) !== null);
    return el.classList.contains(s.slice(1));
  }}
  if (s.startsWith("#")) return el.id === s.slice(1);
  const attrM = s.match(/^\\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\\]$/);
  if (attrM) return attrM[2] !== undefined ? el.getAttribute(attrM[1]) === attrM[2] : el.getAttribute(attrM[1]) !== null;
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

const idMap = new Map();
function reg(el) {{ if (el.id) idMap.set(el.id, el); return el; }}
function buildDoc() {{
  const htmlEl = makeEl("HTML");
  htmlEl.setAttribute("data-layout", "classic");
  const doc = {{
    documentElement: htmlEl,
    listeners: Object.create(null),
    getElementById(id) {{ return idMap.get(id) || null; }},
    createElement(tag) {{
      const e = makeEl(tag);
      const origSet = Object.getOwnPropertyDescriptor(e, "id");
      return new Proxy(e, {{
        set(target, prop, val) {{
          target[prop] = val;
          if (prop === "id" && val) idMap.set(val, target);
          return true;
        }}
      }});
    }},
    createDocumentFragment() {{ return {{ _isFrag: true, children: [], appendChild(c) {{ this.children.push(c); return c; }} }}; }},
    addEventListener(type, fn) {{
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    }},
    dispatch(type, ev) {{
      for (const fn of (this.listeners[type] || [])) fn(ev || {{}});
    }},
    querySelector(sel) {{ return null; }},
  }};
  return doc;
}}

const doc = buildDoc();
const storeMap = new Map();
const fakeStorage = {{
  getItem(k) {{ return storeMap.has(k) ? storeMap.get(k) : null; }},
  setItem(k, v) {{ storeMap.set(k, String(v)); }},
}};

// Build Hub shortcuts + source count pills
const inboxUnreadPill = reg(makeEl("SPAN", "inboxUnreadPill")); inboxUnreadPill.textContent = "4";
const tasksCountPill = reg(makeEl("SPAN", "tasksCountPill")); tasksCountPill.textContent = "7";
const perfActiveCountPill = reg(makeEl("SPAN", "perfActiveCountPill")); perfActiveCountPill.textContent = "2";
const hubNav = reg(makeEl("NAV", "tdHubShortcuts"));
const hubInboxBtn = makeEl("BUTTON"); hubInboxBtn.setAttribute("data-td-hub", "inbox");
const hubInboxBadge = reg(makeEl("SPAN", "tdHubInboxBadge")); hubInboxBtn.appendChild(hubInboxBadge);
const hubTasksBtn = makeEl("BUTTON"); hubTasksBtn.setAttribute("data-td-hub", "tasks");
const hubTasksBadge = reg(makeEl("SPAN", "tdHubTasksBadge")); hubTasksBtn.appendChild(hubTasksBadge);
const hubFleetBtn = makeEl("BUTTON"); hubFleetBtn.setAttribute("data-td-hub", "fleet");
const hubFleetBadge = reg(makeEl("SPAN", "tdHubFleetBadge")); hubFleetBtn.appendChild(hubFleetBadge);
hubNav.appendChild(hubInboxBtn); hubNav.appendChild(hubTasksBtn); hubNav.appendChild(hubFleetBtn);

// Build Cockpit + Pulse + Unified Header pill
const cockpitStrip = reg(makeEl("DIV", "cockpitHealthStrip"));
const cockpitBadge = reg(makeEl("BUTTON", "cockpitHealthBadge")); cockpitBadge.className = "cockpit-badge healthy"; cockpitBadge.textContent = "Healthy";
const cockpitCounters = reg(makeEl("SPAN", "cockpitPackCounters")); cockpitCounters.textContent = "1 Alphas · 0 Betas · 2 Pups running";
const pulseBtn = reg(makeEl("BUTTON", "pulsePillBtn")); pulseBtn.className = "pulse-pill phase-sprint";
const pulseLabel = reg(makeEl("SPAN", "pulsePillLabel")); pulseLabel.textContent = "Pulse";
const pulseDrift = reg(makeEl("SPAN", "pulsePillDrift")); pulseDrift.textContent = "clean";
pulseBtn.appendChild(pulseLabel); pulseBtn.appendChild(pulseDrift);
cockpitStrip.appendChild(cockpitBadge); cockpitStrip.appendChild(cockpitCounters); cockpitStrip.appendChild(pulseBtn);

const healthPill = reg(makeEl("BUTTON", "tdHeaderHealthPill"));
const healthLabel = reg(makeEl("SPAN", "tdHeaderHealthLabel"));
healthPill.appendChild(healthLabel);
const hdrRosterBtn = reg(makeEl("BUTTON", "tdHdrRosterBtn"));
const hdrRosterBadge = reg(makeEl("SPAN", "tdHdrRosterBadge"));
hdrRosterBtn.appendChild(hdrRosterBadge);

// Build Side Drawer with 5 Classic tabs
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

// Build Session List with 1 Alpha row + 1 Council row (verify click listeners survive!)
const sessionList = reg(makeEl("DIV", "sessionList"));
let alphaClicks = 0;
let councilClicks = 0;
const alphaWrap = makeEl("DIV");
const alphaRow = makeEl("DIV"); alphaRow.className = "session-row-wrap tier-alpha"; alphaRow.setAttribute("data-tier", "alpha");
const alphaBtn = makeEl("BUTTON"); alphaBtn.className = "session-item tier-alpha"; alphaBtn.setAttribute("data-id", "alpha_1");
alphaBtn.addEventListener("click", () => {{ alphaClicks += 1; }});
const titleRow = makeEl("DIV"); titleRow.className = "session-title-row";
const titleSpan = makeEl("SPAN"); titleSpan.className = "session-title"; titleSpan.textContent = "🐩 Sable · UI/UX";
titleRow.appendChild(titleSpan); alphaBtn.appendChild(titleRow); alphaRow.appendChild(alphaBtn); alphaWrap.appendChild(alphaRow);

const councilHdr = makeEl("DIV"); councilHdr.className = "council-list-hdr";
const councilWrap = makeEl("DIV"); councilWrap.className = "council-row-wrap";
const councilBtn = makeEl("BUTTON"); councilBtn.className = "session-item"; councilBtn.textContent = "Design Review";
councilBtn.addEventListener("click", () => {{ councilClicks += 1; }});
councilWrap.appendChild(councilBtn);

sessionList.appendChild(alphaWrap);
sessionList.appendChild(councilHdr);
sessionList.appendChild(councilWrap);

const calls = {{ views: [], selectedSessions: [], drawerOpenCalls: [], rerenders: 0 }};
const bridge = {{
  getSessions: () => [
    {{ id: "alpha_1", role: "alpha", status: "running", title: "🐩 Sable · UI/UX", model: "antigravity-pro" }},
    {{ id: "pup_1", role: "pup", status: "running", title: "Phase 2 Builder", model: "local-basalt" }},
  ],
  getCouncils: () => [{{ id: "c1", topic: "Design Review", status: "done" }}],
  getActiveId: () => "alpha_1",
  getActiveProjectId: () => "",
  getFleetSnapshot: () => ({{
    policy: {{ max_basalt_builders: 2, max_basalt_reviewers: 2, max_total_active_agents: 10 }},
    seats: {{ active_total: 4 }},
    workers: {{ basalt_builders_active: 1, basalt_reviewers_active: 0 }},
    local_engine: {{ active_engine: "basalt" }},
  }}),
  selectSession: (id) => calls.selectedSessions.push(id),
  switchView: (v) => calls.views.push(v),
  setDrawerOpen: (open) => {{
    calls.drawerOpenCalls.push(open);
    sideDrawer.classList.toggle("open", open);
  }},
  forceSidebarRerender: () => {{ calls.rerenders += 1; }},
}};

const fakeWin = {{ localStorage: fakeStorage, setTimeout: (fn) => {{ fn(); return 1; }} }};

// 1. Classic mode init: does not rewrite sessionList
const initClassic = api.initTeamDenPhase2(doc, fakeWin, bridge);
const classicEnhancedBefore = sessionList.getAttribute("data-td-enhanced");

// 2. Switch to Team Den mode
doc.documentElement.setAttribute("data-layout", "team-den");
api.handleLayoutModeChanged(doc, bridge, fakeWin);

// Verify hub shortcuts
hubInboxBtn.click();
hubTasksBtn.click();
hubFleetBtn.click();

// Verify moved DOM nodes kept their click handlers
alphaBtn.click();
councilBtn.click();

// Verify Cockpit+Pulse popover open & Escape close
healthPill.click();
const popoverOpened = cockpitStrip.classList.contains("td-cockpit-popover-open");
const ariaExpandedOpen = healthPill.getAttribute("aria-expanded");
doc.dispatch("keydown", {{ key: "Escape" }});
const popoverClosedEsc = !cockpitStrip.classList.contains("td-cockpit-popover-open");

// Verify Pack Roster drawer open, member click-to-jump & Classic tab interop
hdrRosterBtn.click();
const rosterTab = doc.getElementById("drawerTabRoster");
const rosterBody = doc.getElementById("drawerRosterBody");
const rosterOpened = rosterTab.classList.contains("active") && rosterBody.style.display === "flex";
const rosterHasBasalt = rosterBody.innerHTML.indexOf("Basalt 2B / 2R GPU") !== -1;

// Simulate clicking a rendered Pack Roster row -> calls bridge.selectSession
const fakeRosterRow = makeEl("BUTTON");
fakeRosterRow.setAttribute("data-roster-session", "pup_1");
rosterBody.appendChild(fakeRosterRow);
fakeRosterRow.click();

// Verify section collapse toggle persists in localStorage
const secToggle = sessionList.querySelector(".td-sidebar-section-toggle");
if (secToggle) secToggle.click();
const savedSections = storeMap.get(api.SECTION_COLLAPSE_LS_KEY) || "";

// Switch to Classic Artifacts tab -> deactivates Roster
drawerTabArtifacts.click();
const rosterDeactivatedByClassicTab = !rosterTab.classList.contains("active") && rosterBody.style.display === "none";

// Re-open Roster, then switch back to Classic layout -> triggers cleanup + rerender
hdrRosterBtn.click();
doc.documentElement.setAttribute("data-layout", "classic");
api.handleLayoutModeChanged(doc, bridge, fakeWin);
const classicCleanupDone = !rosterTab.classList.contains("active") && sessionList.getAttribute("data-td-enhanced") === null && calls.rerenders >= 1;

console.log(JSON.stringify({{
  initClassicActive: initClassic.active,
  classicEnhancedBefore,
  views: calls.views,
  hubInboxBadge: hubInboxBadge.textContent,
  hubTasksBadge: hubTasksBadge.textContent,
  alphaClicks,
  councilClicks,
  healthLabel: healthLabel.textContent,
  popoverOpened,
  ariaExpandedOpen,
  popoverClosedEsc,
  rosterOpened,
  rosterHasBasalt,
  rosterTabHasClassicDtab: rosterTab.getAttribute("data-dtab"),
  rosterDeactivatedByClassicTab,
  classicCleanupDone,
  drawerOpenCalls: calls.drawerOpenCalls,
  selectedSessions: calls.selectedSessions,
  savedSections,
}}));
"""
        res = _run_node(script)
        self.assertFalse(res["initClassicActive"])
        self.assertIsNone(res["classicEnhancedBefore"])
        self.assertEqual(res["views"], ["inbox", "tasks", "command"])
        self.assertEqual(res["hubInboxBadge"], "4")
        self.assertEqual(res["hubTasksBadge"], "7")
        self.assertEqual(res["alphaClicks"], 1)
        self.assertEqual(res["councilClicks"], 1)
        self.assertIn("Healthy", res["healthLabel"])
        self.assertIn("3 active", res["healthLabel"])
        self.assertTrue(res["popoverOpened"])
        self.assertEqual(res["ariaExpandedOpen"], "true")
        self.assertTrue(res["popoverClosedEsc"])
        self.assertTrue(res["rosterOpened"])
        self.assertTrue(res["rosterHasBasalt"])
        self.assertIsNone(res["rosterTabHasClassicDtab"])
        self.assertTrue(res["rosterDeactivatedByClassicTab"])
        self.assertTrue(res["classicCleanupDone"])
        self.assertEqual(res["selectedSessions"], ["pup_1"])
        self.assertIn("true", res["savedSections"])


# ---------------------------------------------------------------------------
# wp-06a.27 Sidebar polish: nav-bar removal, Filters > collapsible, Command
# rename + Settings gear, zero-dead-end back navigation, uniform alignment.
# ---------------------------------------------------------------------------

_POLISH_CSS = "/* --- Team Den Sidebar Polish (wp-06a.27) --- */"
_POLISH_CSS_END = "/* --- End Team Den Sidebar Polish (wp-06a.27) --- */"
_BACKBARS = (
    'id="inboxSidebarPane"',
    'id="commandSidebarPane"',
    'id="settingsSidebarPane"',
)


class TestTeamDenSidebarPolishStatic(unittest.TestCase):
    """Static invariants for the wp-06a.27 sidebar polish."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = INDEX_HTML.read_bytes()
        cls.js_bytes = MODULE_JS.read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")
        # wp-m2a.6 Monolith Freeze extraction: the Team Den channels rules moved
        # verbatim to css/team-den-channels.css (linked once from index.html).
        cls.channels_css = CHANNELS_CSS.read_text(encoding="utf-8")

    def test_lf_hygiene_and_polish_block_scoping(self) -> None:
        self.assertNotIn(b"\r\n", self.html_bytes, "index.html must use LF endings")
        self.assertNotIn(b"\r\n", self.js_bytes, "team-den-phase2.js must use LF endings")
        self.assertNotIn(b"\xef\xbb\xbf", self.html_bytes, "index.html must not have a BOM")
        self.assertNotIn(b"\xef\xbb\xbf", self.js_bytes, "team-den-phase2.js must not have a BOM")

        # The polish block lives INSIDE the Phase 2 markers, before </style>
        block = _extract_block(self.html, _MARKER_CSS, _MARKER_CSS_END)
        self.assertIn(_POLISH_CSS, block)
        self.assertIn(_POLISH_CSS_END, block)
        self.assertLess(self.html.index(_MARKER_CSS_END), self.html.index("</style>"))
        # And it must not clobber the Phase 3 block that follows.
        self.assertLess(self.html.index(_POLISH_CSS_END), self.html.index("/* --- Team Den Layout Mode Phase 3"))

    def test_navtabs_hidden_only_in_team_den(self) -> None:
        self.assertIn('html[data-layout="team-den"] #navTabs', self.html)
        self.assertIn("#navTabs {\n  display: none;\n}", self.html)
        # Classic must never hide #navTabs
        self.assertNotIn("html[data-layout=\"classic\"] #navTabs", self.html)
        self.assertNotIn(":root #navTabs {\n  display: none", self.html)

    def test_filters_collapsible_markup_and_classic_isolation(self) -> None:
        for hook in (
            'id="tdFiltersToggleRow"',
            'id="tdFiltersToggleBtn"',
            'id="tdFiltersCollapsible"',
            'id="tdFiltersActiveBadge"',
            'id="tdFiltersResetBtn"',
            'id="tdFiltersHint"',
            'aria-controls="tdFiltersCollapsible"',
            'class="td-filters-chevron"',
        ):
            self.assertIn(hook, self.html, f"Missing Filters collapsible hook: {hook}")

        # Collapsed-by-default in CSS and Classic stays default-visible.
        block = _extract_block(self.html, _MARKER_CSS, _MARKER_CSS_END)
        self.assertIn("html[data-layout=\"team-den\"] #tdFiltersCollapsible {\n  display: none;\n}", block)
        self.assertIn('#tdFiltersCollapsible[data-td-filters-open="true"]', block)
        # Classic isolation: toggle row hidden outside Team Den.
        self.assertIn(".td-filters-toggle-row,", block)
        self.assertIn(".td-pane-back-bar {", block)

        # Controls that should always be visible must stay OUTSIDE the collapsible.
        collapsible_start = self.html.index('id="tdFiltersCollapsible"')
        collapsible_end = self.html.index("</div>\n        <div class=\"den-lead-card\"", collapsible_start)
        slice_ = self.html[collapsible_start:collapsible_end]
        for always_visible in ("id=\"searchInput\"", "id=\"roleFilter\"", "id=\"filterBar\""):
            self.assertIn(always_visible, slice_)
        for stay_outside in ("id=\"denLeadCard\"", "id=\"activeProjectFilterBar\"", "id=\"threadsInboxPeekStrip\""):
            self.assertNotIn(stay_outside, slice_, f"{stay_outside} must stay outside the collapsible")

    def test_hub_shortcuts_command_rename_and_settings_gear(self) -> None:
        hub_start = self.html.index('id="tdHubShortcuts"')
        hub_end = self.html.index("</nav>", hub_start)
        hub = self.html[hub_start:hub_end]
        self.assertIn("<span>Inbox</span>", hub)
        self.assertIn("<span>Tasks</span>", hub)
        self.assertIn("<span>Command</span>", hub)
        self.assertNotIn(">Fleet<", hub, "The Fleet label must be renamed to Command")
        self.assertNotIn("Fleet</span>", hub)
        # Backward-compatible hooks retained.
        self.assertIn('id="tdHubFleetBadge"', hub)
        self.assertIn('data-td-hub="fleet"', hub)
        # 4th compact Settings gear button.
        self.assertIn('data-td-hub="settings"', hub)
        self.assertIn("td-hub-gear-btn", hub)
        self.assertIn('aria-label="Settings"', hub)

    def test_zero_dead_end_back_navigation(self) -> None:
        # Every non-Threads pane has a Team Den back-to-threads affordance.
        for pane_id in _BACKBARS:
            pane_start = self.html.index(pane_id)
            next_pane = self.html.find('<div class="sidebar-pane', pane_start + 1)
            pane_slice = self.html[pane_start:next_pane if next_pane != -1 else len(self.html)]
            self.assertIn('class="td-pane-back-bar"', pane_slice, f"{pane_id} lacks a back-bar")
            self.assertIn('data-quick-view="threads"', pane_slice, f"{pane_id} lacks back-to-threads")

        # Inbox pane now matches Command/Settings with its own quick-links footer.
        self.assertIn('id="inboxQuickCommandBtn"', self.html)
        self.assertIn('id="inboxQuickThreadsBtn"', self.html)
        self.assertIn('data-quick-view="command"', self.html)

    def test_uniform_gutter_and_theme_parity(self) -> None:
        block = _extract_block(self.html, _MARKER_CSS, _MARKER_CSS_END)
        # The #sessionList / .sidebar-hearth gutter bands moved verbatim to
        # css/team-den-channels.css; read it alongside the inline block.
        block += "\n" + self.channels_css
        self.assertIn(r"--td-sb-px: 12px;", block)
        # Every band shares the same CSS variable gutter.
        for band in (
            'html[data-layout="team-den"] .sidebar-top',
            'html[data-layout="team-den"] .td-hub-shortcuts',
            'html[data-layout="team-den"] .threads-sidebar-controls',
            'html[data-layout="team-den"] #sessionList',
            'html[data-layout="team-den"] .sidebar-hearth',
            'html[data-layout="team-den"] .td-pane-back-bar',
        ):
            self.assertIn(band, block, f"Missing gutter band: {band}")
        self.assertIn("padding: 12px var(--td-sb-px) 10px;", block)
        self.assertIn("order: -1;", block)
        # Dark + Warm Parchment Light parity for the new controls.
        for sel in (
            'html[data-theme="light"][data-layout="team-den"] #tdFiltersToggleBtn',
            'html[data-theme="light"][data-layout="team-den"] .td-filters-active-badge',
            'html[data-theme="light"][data-layout="team-den"] #tdFiltersResetBtn',
            'html[data-theme="light"][data-layout="team-den"] .td-pane-back-bar',
            'html[data-theme="light"][data-layout="team-den"] .td-hub-btn',
            'html[data-layout="team-den"] body.theme-light #tdFiltersToggleBtn',
        ):
            self.assertIn(sel, block, f"Missing light-parity selector: {sel}")

    def test_js_wiring_and_container_order(self) -> None:
        # viewMap + storage key + exports + slash-shortcut open call.
        self.assertIn('fleet: "command"', self.js)
        self.assertIn('command: "command"', self.js)
        self.assertIn('settings: "settings"', self.js)
        self.assertIn('const FILTERS_OPEN_LS_KEY = "wolfeden_td_filters_open";', self.js)
        for fn in ("readFiltersOpen", "writeFiltersOpen", "countActiveFilters", "syncFiltersUI", "setFiltersOpen"):
            self.assertIn(f"{fn}: {fn},", self.js, f"{fn} must be exported on WolfeDenTeamDenPhase2")

        self.assertIn("WolfeDenTeamDenPhase2.setFiltersOpen(true)", self.html)

    def test_node_syntax_check_module_and_inline(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node binary not available")

        proc_mod = subprocess.run(
            [node, "--check", str(MODULE_JS)],
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(proc_mod.returncode, 0, f"node --check failed: {proc_mod.stderr}")

        inline_js = "\n;\n".join(
            m.group(1)
            for m in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", self.html, re.S)
        )
        with tempfile.TemporaryDirectory() as tmp:
            tf = pathlib.Path(tmp) / "inline.js"
            tf.write_text(inline_js, encoding="utf-8", newline="\n")
            proc_idx = subprocess.run(
                [node, "--check", str(tf)],
                capture_output=True, text=True, timeout=20, check=False,
            )
        self.assertEqual(proc_idx.returncode, 0, f"node --check failed on inline scripts:\n{proc_idx.stderr}")


class TestTeamDenSidebarPolishPureHelpers(unittest.TestCase):
    """Pure-helper tests for the Filters controller via Node.js."""

    def test_count_active_filters_and_persistence(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
const api = require({mod_path});
const assert = require("assert");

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
function makeEl(tag, id) {{
  const el = {{ tagName: String(tag || "DIV").toUpperCase(), id: id || "", attrs: Object.create(null), style: {{}}, value: "", listeners: Object.create(null), get className() {{ return Array.from(this.classList._set).join(" "); }}, set className(v) {{ this.classList._set.clear(); String(v || "").split(/\\s+/).filter(Boolean).forEach(c => this.classList._set.add(c)); }} }};
  el.classList = makeClassList(el);
  el.setAttribute = (k, v) => {{ el.attrs[k] = String(v); }};
  el.getAttribute = (k) => (k in el.attrs ? el.attrs[k] : null);
  el.addEventListener = (type, fn) => {{ if (!el.listeners[type]) el.listeners[type] = []; el.listeners[type].push(fn); }};
  el.dispatch = (type) => {{ for (const fn of (el.listeners[type] || [])) fn({{ target: el, type, stopPropagation() {{}} }}); }};
  el.click = () => el.dispatch("click");
  el.dispatchEvent = (ev) => {{ el.dispatch(ev && ev.type ? ev.type : "click"); return true; }};
  el.focus = () => {{ el._focused = true; }};
  return el;
}}

const storeMap = new Map();
const storage = {{
  getItem(k) {{ return storeMap.has(k) ? storeMap.get(k) : null; }},
  setItem(k, v) {{ storeMap.set(k, String(v)); }},
}};

const idMap = new Map();
function reg(el) {{ if (el.id) idMap.set(el.id, el); return el; }}
const doc = {{ getElementById: (id) => idMap.get(id) || null }};

const search = reg(makeEl("INPUT", "searchInput"));
const role = reg(makeEl("SELECT", "roleFilter")); role.value = "all";
const source = reg(makeEl("SELECT", "sourceFilter")); source.value = "all";
const fav = reg(makeEl("BUTTON", "favFilterBtn"));
const archived = reg(makeEl("BUTTON", "archiveFilterBtn"));
const collapsible = reg(makeEl("DIV", "tdFiltersCollapsible"));
const pane = reg(makeEl("DIV", "threadsSidebarPane"));
const toggle = reg(makeEl("BUTTON", "tdFiltersToggleBtn"));
const badge = reg(makeEl("SPAN", "tdFiltersActiveBadge"));
const reset = reg(makeEl("BUTTON", "tdFiltersResetBtn"));

// Mirror the production click handlers so Reset can genuinely toggle these off.
fav.addEventListener("click", () => {{ fav.setAttribute("aria-pressed", fav.getAttribute("aria-pressed") === "true" ? "false" : "true"); }});
archived.addEventListener("click", () => {{ archived.setAttribute("aria-pressed", archived.getAttribute("aria-pressed") === "true" ? "false" : "true"); }});

const out = {{}};
out.count0 = api.countActiveFilters(doc);

search.value = "sable";
out.countSearch = api.countActiveFilters(doc);

role.value = "alpha";
out.countSearchRole = api.countActiveFilters(doc);

archived.setAttribute("aria-pressed", "true");
fav.setAttribute("aria-pressed", "true");
out.countFiveFilters = api.countActiveFilters(doc);

// Reset returns every filter to neutral + clears the count.
api.resetFilters(doc, storage);
out.countAfterReset = api.countActiveFilters(doc);
out.searchAfterReset = search.value;
out.roleAfterReset = role.value;
out.sourceAfterReset = source.value;
out.archivedAriaAfterReset = archived.getAttribute("aria-pressed");
out.favAriaAfterReset = fav.getAttribute("aria-pressed");

// Collapsed by default, persists when opened/closed.
out.defaultOpen = api.readFiltersOpen(storage);
let sync = api.syncFiltersUI(doc, storage);
out.collapsibleDefaultAttr = collapsible.getAttribute("data-td-filters-open");
out.toggleDefaultAria = toggle.getAttribute("aria-expanded");
out.badgeHiddenWhenZero = badge.style.display;

api.setFiltersOpen(true, doc, storage);
out.persistedAfterOpen = storeMap.get(api.FILTERS_OPEN_LS_KEY);
out.collapsibleOpenAttr = collapsible.getAttribute("data-td-filters-open");
out.toggleOpenAria = toggle.getAttribute("aria-expanded");

search.value = "x";
sync = api.syncFiltersUI(doc, storage);
out.badgeShownWhenActive = badge.style.display;
out.badgeText = badge.textContent;
out.resetShownWhenActive = reset.style.display;

api.setFiltersOpen(false, doc, storage);
out.persistedAfterClose = storeMap.get(api.FILTERS_OPEN_LS_KEY);
out.toggleClosedAria = toggle.getAttribute("aria-expanded");

console.log(JSON.stringify(out));
"""
        res = _run_node(script)
        self.assertEqual(res["count0"], 0)
        self.assertEqual(res["countSearch"], 1)
        self.assertEqual(res["countSearchRole"], 2)
        self.assertEqual(res["countFiveFilters"], 4)
        self.assertEqual(res["countAfterReset"], 0)
        self.assertEqual(res["searchAfterReset"], "")
        self.assertEqual(res["roleAfterReset"], "all")
        self.assertEqual(res["sourceAfterReset"], "all")
        self.assertEqual(res["archivedAriaAfterReset"], "false")
        self.assertEqual(res["favAriaAfterReset"], "false")
        self.assertFalse(res["defaultOpen"])
        self.assertEqual(res["collapsibleDefaultAttr"], "false")
        self.assertEqual(res["toggleDefaultAria"], "false")
        self.assertEqual(res["badgeHiddenWhenZero"], "none")
        self.assertEqual(res["persistedAfterOpen"], "true")
        self.assertEqual(res["collapsibleOpenAttr"], "true")
        self.assertEqual(res["toggleOpenAria"], "true")
        self.assertEqual(res["badgeShownWhenActive"], "inline-flex")
        self.assertEqual(res["badgeText"], "1")
        self.assertEqual(res["resetShownWhenActive"], "inline-flex")
        self.assertEqual(res["persistedAfterClose"], "false")
        self.assertEqual(res["toggleClosedAria"], "false")


class TestTeamDenSidebarPolishDomController(unittest.TestCase):
    """Simulated-DOM controller tests for hub routing, back-bars and the toggle."""

    def test_hub_routing_backbar_command_gear_and_filters_toggle(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
const api = require({mod_path});

function makeClassList(el) {{
  const set = new Set();
  return {{
    add() {{ for (const c of arguments) if (c) set.add(c); }},
    remove() {{ for (const c of arguments) set.delete(c); }},
    contains(c) {{ return set.has(c); }},
    toggle(c, force) {{ const n = force === undefined ? !set.has(c) : Boolean(force); if (n) set.add(c); else set.delete(c); return n; }},
    _set: set,
  }};
}}
function matches(el, sel) {{
  if (!el || !sel) return false;
  const s = sel.trim();
  if (s.startsWith(".")) {{
    const m = s.match(/^\\.([a-zA-Z0-9_-]+)\\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\\]$/);
    if (m) return el.classList.contains(m[1]) && (m[3] !== undefined ? el.getAttribute(m[2]) === m[3] : el.getAttribute(m[2]) !== null);
    const parts = s.split(" ");
    if (parts.length === 2) {{
      let cur = el.parentNode;
      while (cur) {{ if (matches(cur, parts[0])) return matches(el, parts[1]); cur = cur.parentNode; }}
      return false;
    }}
    if (parts.length === 3) {{
      let cur = el.parentNode;
      while (cur) {{ if (matches(cur, parts[0]) && matches(cur, parts[1])) return matches(el, parts[2]); cur = cur.parentNode; }}
      return false;
    }}
    return el.classList.contains(s.slice(1));
  }}
  if (s.startsWith("#")) return el.id === s.slice(1);
  const attrM = s.match(/^\\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\\]$/);
  if (attrM) return attrM[2] !== undefined ? el.getAttribute(attrM[1]) === attrM[2] : el.getAttribute(attrM[1]) !== null;
  return false;
}}
function makeEl(tag, id) {{
  const el = {{
    tagName: String(tag || "DIV").toUpperCase(), id: id || "", attrs: Object.create(null), style: {{}}, value: "", children: [], parentNode: null, listeners: Object.create(null), _text: "",
    get firstChild() {{ return this.children[0] || null; }},
    get className() {{ return Array.from(this.classList._set).join(" "); }},
    set className(v) {{ this.classList._set.clear(); String(v || "").split(/\\s+/).filter(Boolean).forEach(c => this.classList._set.add(c)); }},
    get textContent() {{ if (this.children.length === 0) return this._text; return this._text + this.children.map(c => c.textContent).join(""); }},
    set textContent(v) {{ this._text = String(v == null ? "" : v); this.children = []; }},
    set innerHTML(v) {{ this._html = String(v == null ? "" : v); }},
    get innerHTML() {{ return this._html || ""; }},
    setAttribute(k, v) {{ this.attrs[k] = String(v); }},
    getAttribute(k) {{ return k in this.attrs ? this.attrs[k] : null; }},
    removeAttribute(k) {{ delete this.attrs[k]; }},
    appendChild(child) {{
      if (!child) return child;
      if (child._isFrag) {{ for (const c of child.children.slice()) this.appendChild(c); return child; }}
      if (child.parentNode) {{ const i = child.parentNode.children.indexOf(child); if (i !== -1) child.parentNode.children.splice(i, 1); }}
      child.parentNode = this; this.children.push(child); return child;
    }},
    insertBefore(child, ref) {{
      if (!ref) return this.appendChild(child);
      if (child.parentNode) {{ const o = child.parentNode.children.indexOf(child); if (o !== -1) child.parentNode.children.splice(o, 1); }}
      const idx = this.children.indexOf(ref); child.parentNode = this;
      if (idx === -1) this.children.push(child); else this.children.splice(idx, 0, child);
      return child;
    }},
    removeChild(child) {{ const i = this.children.indexOf(child); if (i !== -1) {{ this.children.splice(i, 1); child.parentNode = null; }} return child; }},
    replaceChildren(node) {{ this.children = []; if (node) this.appendChild(node); }},
    addEventListener(type, fn) {{ if (!this.listeners[type]) this.listeners[type] = []; this.listeners[type].push(fn); }},
    dispatch(type, ev) {{
      const base = Object.assign({{ target: this, _stopped: false, stopPropagation() {{ this._stopped = true; }} }}, ev || {{}});
      let cur = this;
      while (cur) {{ for (const fn of (cur.listeners && cur.listeners[type] ? cur.listeners[type] : [])) fn(base); if (base._stopped) break; cur = cur.parentNode; }}
    }},
    dispatchEvent(ev) {{ this.dispatch(ev && ev.type ? ev.type : "click", ev); return true; }},
    click() {{ this.dispatch("click"); }},
    focus() {{ this._focused = true; }},
    contains(other) {{ let cur = other; while (cur) {{ if (cur === this) return true; cur = cur.parentNode; }} return false; }},
    closest(sel) {{ let cur = this; while (cur) {{ if (matches(cur, sel)) return cur; cur = cur.parentNode; }} return null; }},
    querySelector(sel) {{ return queryAll(this, sel)[0] || null; }},
    querySelectorAll(sel) {{ return queryAll(this, sel); }},
  }};
  el.classList = makeClassList(el);
  return el;
}}
function queryAll(root, sel) {{
  const out = [];
  (function walk(node) {{ for (const c of node.children || []) {{ if (matches(c, sel)) out.push(c); walk(c); }} }})(root);
  return out;
}}

const idMap = new Map();
function reg(el) {{ if (el.id) idMap.set(el.id, el); return el; }}
const htmlEl = makeEl("HTML"); htmlEl.setAttribute("data-layout", "classic");
const doc = {{
  documentElement: htmlEl,
  listeners: Object.create(null),
  getElementById(id) {{ return idMap.get(id) || null; }},
  createElement(tag) {{
    const e = makeEl(tag);
    return new Proxy(e, {{ set(t, p, v) {{ t[p] = v; if (p === "id" && v) idMap.set(v, t); return true; }} }});
  }},
  createDocumentFragment() {{ return {{ _isFrag: true, children: [], appendChild(c) {{ this.children.push(c); return c; }} }}; }},
  addEventListener(type, fn) {{ if (!this.listeners[type]) this.listeners[type] = []; this.listeners[type].push(fn); }},
  dispatch(type, ev) {{ for (const fn of (this.listeners[type] || [])) fn(ev || {{}}); }},
  querySelector() {{ return null; }},
}};

const storeMap = new Map();
const storage = {{
  getItem(k) {{ return storeMap.has(k) ? storeMap.get(k) : null; }},
  setItem(k, v) {{ storeMap.set(k, String(v)); }},
}};
const win = {{ localStorage: storage, setTimeout: (fn) => {{ fn(); return 1; }} }};

// #appSidebar with #tdHubShortcuts (Inbox/Tasks/Command/Settings) + panes with back-bars.
const appSidebar = reg(makeEl("ASIDE", "appSidebar"));
const hubNav = reg(makeEl("NAV", "tdHubShortcuts"));
const hubInbox = makeEl("BUTTON"); hubInbox.setAttribute("data-td-hub", "inbox");
const hubTasks = makeEl("BUTTON"); hubTasks.setAttribute("data-td-hub", "tasks");
const hubCommand = makeEl("BUTTON"); hubCommand.setAttribute("data-td-hub", "fleet");
const hubSettings = makeEl("BUTTON"); hubSettings.setAttribute("data-td-hub", "settings");
for (const b of [hubInbox, hubTasks, hubCommand, hubSettings]) {{ hubNav.appendChild(b); }}
appSidebar.appendChild(hubNav);

const threadsPane = reg(makeEl("DIV", "threadsSidebarPane"));
const inboxPane = reg(makeEl("DIV", "inboxSidebarPane"));
const commandPane = reg(makeEl("DIV", "commandSidebarPane"));
const settingsPane = reg(makeEl("DIV", "settingsSidebarPane"));
const backBtn = makeEl("BUTTON"); backBtn.className = "td-pane-back-btn"; backBtn.setAttribute("data-quick-view", "threads");
const jumpPill = makeEl("BUTTON"); jumpPill.className = "td-pane-jump-pill"; jumpPill.setAttribute("data-quick-view", "command");
const inboxBackBar = makeEl("DIV"); inboxBackBar.className = "td-pane-back-bar";
inboxBackBar.appendChild(backBtn); inboxBackBar.appendChild(jumpPill);
inboxPane.appendChild(inboxBackBar); appSidebar.appendChild(inboxPane);
appSidebar.appendChild(commandPane); appSidebar.appendChild(settingsPane);

const search = reg(makeEl("INPUT", "searchInput"));
const collapsible = reg(makeEl("DIV", "tdFiltersCollapsible"));
threadsPane.appendChild(search); threadsPane.appendChild(collapsible);
const filtersToggle = reg(makeEl("BUTTON", "tdFiltersToggleBtn"));
const filtersReset = reg(makeEl("BUTTON", "tdFiltersResetBtn"));
const badge = reg(makeEl("SPAN", "tdFiltersActiveBadge"));

const calls = {{ views: [] }};
const bridge = {{ switchView: (v) => calls.views.push(v) }};

api.initTeamDenPhase2(doc, win, bridge);
api.initTeamDenPhase2(doc, win, bridge);  // second call exercises the data-td-bound guards

hubInbox.click();
hubTasks.click();
hubCommand.click();
hubSettings.click();
backBtn.click();
jumpPill.click();

// Filters toggle open/close with persistence.
filtersToggle.click();
const openAttr = collapsible.getAttribute("data-td-filters-open");
const openAria = filtersToggle.getAttribute("aria-expanded");
const openLsd = storeMap.get(api.FILTERS_OPEN_LS_KEY);
const focusedOnOpen = search._focused === true;
filtersToggle.click();
const closedAttr = collapsible.getAttribute("data-td-filters-open");

// Active filter keeps the badge live (input listener resyncs).
search.value = "sable";
search.dispatch("input");
const badgeAfterInput = badge.style.display;
const badgeText = badge.textContent;

// Reset clears and hides the badge.
filtersReset.click();
const badgeAfterReset = badge.style.display;
const searchAfterReset = search.value;

console.log(JSON.stringify({{
  views: calls.views,
  openAttr,
  openAria,
  openLsd,
  focusedOnOpen,
  closedAttr,
  badgeAfterInput,
  badgeText,
  badgeAfterReset,
  searchAfterReset,
}}));
"""
        res = _run_node(script)
        self.assertEqual(res["views"], ["inbox", "tasks", "command", "settings", "threads", "command"])
        self.assertEqual(res["openAttr"], "true")
        self.assertEqual(res["openAria"], "true")
        self.assertEqual(res["openLsd"], "true")
        self.assertTrue(res["focusedOnOpen"])
        self.assertEqual(res["closedAttr"], "false")
        self.assertEqual(res["badgeAfterInput"], "inline-flex")
        self.assertEqual(res["badgeText"], "1")
        self.assertEqual(res["badgeAfterReset"], "none")
        self.assertEqual(res["searchAfterReset"], "")


if __name__ == "__main__":
    unittest.main()
