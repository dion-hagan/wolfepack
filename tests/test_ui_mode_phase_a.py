#!/usr/bin/env python3
"""Hermetic tests for Standard vs. Power User UI Mode Phase A (Bead wp-06a.21).

Verifies:
1. Static invariants in packages/wolfeden/index.html and
   packages/wolfeden/js/ui-mode.js: LF endings, UTF-8 without BOM, scoped CSS
   markers in order before ``</style>``, the zero-DOM-deletion guarantee (every
   original ``#sec-*`` card and nav jump target still mounted), the 8
   power-tier cards + power-tier rows, the pre-paint boot, the
   ``#settingsManagedByPackBanner`` escape hatch, the ``SETTINGS_SECTION_IDS``
   addition, the ``applySettingsSearch`` hook, and ``node --check``.
2. Pure JS helpers in packages/wolfeden/js/ui-mode.js via Node.js
   (``normalizeUiMode`` aliases, stored-mode read/write round-trip, and the
   power/standard section registries).
3. Simulated-DOM controller lifecycle via Node.js (pre-paint-consistent boot,
   instant ``setUiMode``/``toggleUiMode`` with persistence + button/banner sync
   + ``wolfeden:ui-mode-changed``, Settings-search reveal with a 1-click
   ``Power User`` pill and clean snap-back, and ``initUiMode`` wiring of the
   segmented control, quick toggles, the banner button, and the Appearance
   layout buttons delegating to ``WolfeDenTeamDenLayout``).

100% hermetic: installs tests._isolation sandbox and runs Node in throwaway
temp files without touching live WolfeDen state, with zero browser or network
dependencies.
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
MODULE_JS = WOLFEDEN_DIR / "js" / "ui-mode.js"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

_MARKER_CSS = "/* --- Standard vs. Power User UI Mode (wp-06a.21) --- */"
_MARKER_CSS_END = "/* --- End Standard vs. Power User UI Mode (wp-06a.21) --- */"
_PHASE3_END = "/* --- End Team Den Layout Mode Phase 3 (wp-06a.16) --- */"

# The 8 agent-managed infrastructure sections hidden in Standard mode.
POWER_SECTION_IDS = (
    "sec-naming",
    "packProfilesCard",
    "sec-routing",
    "sec-mapping",
    "sec-permissions",
    "ccrManagerCard",
    "sec-lan-hub",
    "sec-ngrok",
)

# Every #sec-* / card ID that existed before wp-06a.21 must stay mounted.
# Zero DOM deletion: existing tests, deep links and APIs depend on these.
PRESERVED_CARD_IDS = (
    "sec-den-lead",
    "sec-naming",
    "packAdvisorCard",
    "packProfilesCard",
    "sec-routing",
    "sec-mapping",
    "sec-quota",
    "sec-workspace",
    "sec-permissions",
    "ccrManagerCard",
    "sec-lan-hub",
    "sec-ngrok",
    "sec-updates",
)

# Advanced rows inside the 3 simplified cards that Standard mode tucks away.
POWER_ROW_IDS = (
    "dl-thread",
    "dl-model-stack",
    "dl-direct-wake",
    "dl-solve-perms",
    "low-spend-auto-vllm",
    "allow-den-lead-engine-switch",
    "provider-weekly-caps",
    "overload-burn-guard",
    "maintenance-mode",
    "mirror-antigravity-desktop",
    "warm-sessions",
    "auto-compact",
    "server-restart-mode",
    "pulse-checkpoints",
)

# Everyday rows inside the 3 simplified cards that must STAY visible in Standard.
STANDARD_ROW_IDS = (
    "dl-alpha",
    "low-spend-mode",
    "low-spend-auto",
    "spend-fallback-caps",
    "notify-pack",
    "default-cwd",
    "desktop-notifications",
    "auto-archive-pups",
    "auto-archive-councils",
    "thread-tag-visibility",
)

# Controls behind those advanced rows: hidden by CSS, never removed from the DOM.
PRESERVED_CONTROL_IDS = (
    "dlThreadSelect",
    "dlModelStackSelect",
    "dlDirectWakeSelect",
    "dlSolvePermsCheck",
    "lowSpendAutoVllmToggle",
    "allowDenLeadEngineSwitchToggle",
    "antigravityWeeklyLimitInput",
    "codexWeeklyLimitInput",
    "overloadGuardToggle",
    "maintenanceModeToggle",
    "mirrorAntigravityDesktopToggle",
    "warmSessionsToggle",
    "autoCompactToggle",
    "serverRestartModeSelect",
    "pulseEnabledToggle",
    "lowSpendToggle",
    "dlAlphaSelect",
    "settingsDefaultCwd",
)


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
            timeout=25,
            check=False,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"Node script failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return json.loads(proc.stdout.strip())


# Shared simulated-DOM harness: a minimal selector engine, bubbling events and
# a document root whose children are walkable by querySelectorAll.
_DOM_HARNESS = r"""
function makeClassList(el) {
  const set = new Set();
  return {
    add() { for (const c of arguments) if (c) set.add(c); },
    remove() { for (const c of arguments) set.delete(c); },
    contains(c) { return set.has(c); },
    toggle(c, force) {
      const next = force === undefined ? !set.has(c) : Boolean(force);
      if (next) set.add(c); else set.delete(c);
      return next;
    },
    _set: set,
  };
}

function matchSimple(el, sel) {
  if (!el || !sel) return false;
  let rest = String(sel).trim();
  if (!rest) return false;
  let m = rest.match(/^#([A-Za-z0-9_-]+)/);
  if (m) {
    if (el.id !== m[1]) return false;
    rest = rest.slice(m[0].length);
  }
  while (true) {
    const cm = rest.match(/^\.([A-Za-z0-9_-]+)/);
    if (!cm) break;
    if (!el.classList.contains(cm[1])) return false;
    rest = rest.slice(cm[0].length);
  }
  while (true) {
    const am = rest.match(/^\[([A-Za-z0-9_-]+)(?:="([^"]*)")?\]/);
    if (!am) break;
    const got = el.getAttribute(am[1]);
    if (am[2] === undefined) {
      if (got === null) return false;
    } else if (got !== am[2]) {
      return false;
    }
    rest = rest.slice(am[0].length);
  }
  if (rest.length) {
    if (!/^[A-Za-z][A-Za-z0-9]*$/.test(rest)) return false;
    if (el.tagName !== rest.toUpperCase()) return false;
  }
  return true;
}

function matches(el, sel) {
  if (!el || !sel) return false;
  const parts = String(sel).trim().split(/\s+/).filter(Boolean);
  if (!parts.length) return false;
  if (!matchSimple(el, parts[parts.length - 1])) return false;
  let cur = el.parentNode;
  for (let i = parts.length - 2; i >= 0; i -= 1) {
    let found = false;
    while (cur) {
      if (cur.nodeType === 1 && matchSimple(cur, parts[i])) { found = true; break; }
      cur = cur.parentNode;
    }
    if (!found) return false;
    cur = cur.parentNode;
  }
  return true;
}

function queryAll(root, sel) {
  const out = [];
  (function walk(node) {
    for (const c of node.children || []) {
      if (c.nodeType === 1 && matches(c, sel)) out.push(c);
      walk(c);
    }
  })(root);
  return out;
}

function makeEl(tag, id) {
  const el = {
    nodeType: 1,
    tagName: String(tag || "DIV").toUpperCase(),
    id: id || "",
    attrs: Object.create(null),
    style: {},
    children: [],
    parentNode: null,
    listeners: Object.create(null),
    _text: "",
    get className() { return Array.from(this.classList._set).join(" "); },
    set className(val) {
      this.classList._set.clear();
      String(val || "").split(/\s+/).filter(Boolean).forEach(c => this.classList._set.add(c));
    },
    get textContent() {
      if (this.children.length === 0) return this._text;
      return this._text + this.children.map(c => c.textContent).join("");
    },
    set textContent(v) { this._text = String(v == null ? "" : v); this.children = []; },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    removeAttribute(k) { delete this.attrs[k]; },
    appendChild(child) {
      if (!child) return child;
      if (child.parentNode && child.parentNode.children) {
        const i = child.parentNode.children.indexOf(child);
        if (i !== -1) child.parentNode.children.splice(i, 1);
      }
      child.parentNode = this;
      this.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = this.children.indexOf(child);
      if (idx !== -1) { this.children.splice(idx, 1); child.parentNode = null; }
      return child;
    },
    addEventListener(type, fn) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    },
    dispatch(type, ev) {
      const base = Object.assign({ type: type, target: this, _stopped: false,
        stopPropagation() { this._stopped = true; },
        preventDefault() { this._prevented = true; } }, ev || {});
      let cur = this;
      while (cur) {
        for (const fn of (cur.listeners && cur.listeners[type] ? cur.listeners[type] : [])) fn(base);
        if (base._stopped) break;
        cur = cur.parentNode;
      }
      return base;
    },
    click() { return this.dispatch("click"); },
    closest(sel) {
      let cur = this;
      while (cur) { if (cur.nodeType === 1 && matches(cur, sel)) return cur; cur = cur.parentNode; }
      return null;
    },
    querySelector(sel) { return queryAll(this, sel)[0] || null; },
    querySelectorAll(sel) { return queryAll(this, sel); },
  };
  el.classList = makeClassList(el);
  return el;
}
"""


class TestUiModePhaseAStatic(unittest.TestCase):
    """Static invariants for index.html and ui-mode.js."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.html_bytes = INDEX_HTML.read_bytes()
        cls.js_bytes = MODULE_JS.read_bytes()
        cls.html = cls.html_bytes.decode("utf-8")
        cls.js = cls.js_bytes.decode("utf-8")

    def test_files_exist_and_use_lf_endings_without_bom(self) -> None:
        self.assertTrue(MODULE_JS.is_file(), "packages/wolfeden/js/ui-mode.js must exist")
        self.assertTrue(INDEX_HTML.is_file())
        self.assertNotIn(b"\r\n", self.js_bytes, "ui-mode.js must use LF endings")
        self.assertNotIn(b"\r\n", self.html_bytes, "index.html must use LF endings")
        self.assertFalse(self.js_bytes.startswith(b"\xef\xbb\xbf"), "ui-mode.js must not have a BOM")
        self.assertFalse(self.html_bytes.startswith(b"\xef\xbb\xbf"), "index.html must not have a BOM")

    def test_css_block_markers_ordering_and_selectors(self) -> None:
        block = _extract_block(self.html, _MARKER_CSS, _MARKER_CSS_END)
        self.assertIn(_PHASE3_END, self.html)
        self.assertLess(self.html.index(_PHASE3_END), self.html.index(_MARKER_CSS))
        self.assertLess(self.html.index(_MARKER_CSS_END), self.html.index("</style>"))

        for sel in (
            'html[data-ui-mode="standard"] [data-ui-tier="power"]:not(.ui-mode-search-revealed)',
            'html[data-ui-mode="standard"] .settings-nav-item[data-ui-tier="power"]:not(.ui-mode-search-revealed)',
            ".ui-mode-search-revealed",
            ".ui-mode-seg",
            ".ui-mode-seg-btn",
            "#sec-appearance",
            "#settingsManagedByPackBanner",
            ".ui-mode-search-badge",
            ".ui-mode-quick-btn",
            ".appearance-layout-btn",
            'html[data-theme="light"]',
            "body.theme-light",
            "prefers-reduced-motion: reduce",
        ):
            self.assertIn(sel, block, f"Missing wp-06a.21 CSS rule/selector: {sel}")
        self.assertIn("display: none !important;", block)

        # The reveal must never clobber an inline display (no `revert`, which
        # would break the rows/buttons that carry style="display:flex").
        self.assertNotIn("display: revert", block)

    def test_prepaint_boot_reads_storage_and_defaults_to_standard(self) -> None:
        boot_start = self.html.index("Apply saved theme and layout mode before first paint")
        boot_end = self.html.index("</script>", boot_start)
        boot = self.html[boot_start:boot_end]
        self.assertIn('localStorage.getItem("wolfeden_ui_mode")', boot)
        self.assertIn('"power"', boot)
        self.assertIn('"standard"', boot)
        self.assertIn('setAttribute("data-ui-mode", uiMode)', boot)
        self.assertIn('classList.add("ui-mode-power")', boot)
        # Boot runs after the layout/density block, in the same pre-paint IIFE.
        self.assertLess(boot.index("data-density"), boot.index("wolfeden_ui_mode"))

    def test_zero_dom_deletion_every_original_card_and_nav_target_still_mounted(self) -> None:
        for card_id in PRESERVED_CARD_IDS:
            self.assertIn(
                f'<div class="settings-card" id="{card_id}"',
                self.html,
                f"card #{card_id} was deleted; wp-06a.21 forbids DOM deletion",
            )
            self.assertIn(
                f'data-settings-jump="{card_id}"',
                self.html,
                f"nav jump target {card_id} was deleted",
            )
        self.assertIn('<div class="settings-card" id="sec-appearance"', self.html)
        self.assertIn('data-settings-jump="sec-appearance"', self.html)

        # Controls behind the hidden rows are hidden by CSS, never removed.
        for ctrl_id in PRESERVED_CONTROL_IDS:
            self.assertIn(f'id="{ctrl_id}"', self.html, f"control #{ctrl_id} was removed")

    def test_power_tier_cards_nav_and_rows_are_marked(self) -> None:
        for section_id in POWER_SECTION_IDS:
            self.assertIn(
                f'<div class="settings-card" id="{section_id}" data-ui-tier="power">',
                self.html,
                f"power card #{section_id} is not tagged data-ui-tier=power",
            )
            self.assertRegex(
                self.html,
                r'data-settings-jump="' + re.escape(section_id) + r'"[^>]*data-ui-tier="power"',
                f"power nav item {section_id} is not tagged data-ui-tier=power",
            )

        for row_id in POWER_ROW_IDS:
            self.assertRegex(
                self.html,
                r'data-setting-row="' + re.escape(row_id) + r'"[^>]*data-ui-tier="power"',
                f"advanced row {row_id} is not tagged data-ui-tier=power",
            )

        for row_id in STANDARD_ROW_IDS:
            self.assertRegex(
                self.html,
                r'data-setting-row="' + re.escape(row_id) + r'"(?![^>]*data-ui-tier="power")',
                f"everyday row {row_id} must stay visible in Standard mode",
            )

        # Exactly the 8 declared power cards -- no accidental extras.
        tagged_cards = re.findall(r'<div class="settings-card" id="([^"]+)" data-ui-tier="power">', self.html)
        self.assertEqual(sorted(tagged_cards), sorted(POWER_SECTION_IDS))
        self.assertEqual(len(POWER_SECTION_IDS), 8)

        # The module's registry must agree with the markup.
        for section_id in POWER_SECTION_IDS:
            self.assertIn(f'"{section_id}"', self.js, f"module registry missing {section_id}")

    def test_appearance_card_and_banner_wiring(self) -> None:
        card_start = self.html.index('id="sec-appearance"')
        card = self.html[card_start: self.html.index('<div class="settings-card" id="sec-den-lead"')]
        self.assertIn('id="settingsUiModeSeg"', card)
        self.assertIn('data-ui-mode-btn="standard"', card)
        self.assertIn('data-ui-mode-btn="power"', card)
        self.assertIn("Standard (Default)", card)
        self.assertIn("Power User", card)
        self.assertIn('data-appearance-layout-btn="classic"', card)
        self.assertIn('data-appearance-layout-btn="team-den"', card)
        self.assertIn("data-wolfeden-theme-toggle", card)
        # The card leads the Settings view, before the old first card.
        self.assertLess(card_start, self.html.index('<div class="settings-card" id="sec-den-lead"'))

        self.assertIn('id="settingsManagedByPackBanner"', self.html)
        self.assertIn('id="settingsEnablePowerBtn"', self.html)
        self.assertIn("8 technical sections are managed by your Pack", self.html)
        self.assertIn("Switch to Power User", self.html)
        # Banner sits after #sec-updates and before the view closes.
        self.assertLess(self.html.index('id="checkUpdateBtn"'), self.html.index('id="settingsManagedByPackBanner"'))
        self.assertLess(self.html.index('id="settingsManagedByPackBanner"'), self.html.index('id="schedulesView"'))

    def test_quick_toggles_mounted_in_sidebar_and_mobile_footer(self) -> None:
        self.assertIn('id="sidebarUiModeToggle"', self.html)
        self.assertIn('id="mobileUiModeToggle"', self.html)
        # wp-06a.22 (Phase B) added a third quick toggle: the #tasksUiModeToggle
        # quick-link in the Tasks view. Phase A's two original toggles are unchanged.
        self.assertEqual(self.html.count("data-ui-mode-quick-toggle"), 3)
        for toggle_id in ("sidebarUiModeToggle", "mobileUiModeToggle", "tasksUiModeToggle"):
            self.assertRegex(
                self.html,
                r'id="' + toggle_id + r'"[^>]*data-ui-mode-quick-toggle',
                f"{toggle_id} must carry data-ui-mode-quick-toggle",
            )

    def test_script_include_init_and_settings_search_hook(self) -> None:
        self.assertIn('<script src="/js/ui-mode.js"></script>', self.html)
        # Loaded right after team-den-phase3.js and initialized on load.
        self.assertLess(
            self.html.index('<script src="/js/team-den-phase3.js"></script>'),
            self.html.index('<script src="/js/ui-mode.js"></script>'),
        )
        self.assertIn("WolfeDenUiMode.initUiMode(document, window)", self.html)

        # #sec-appearance joins the recorded scroll-spy order, at the front.
        self.assertRegex(
            self.html,
            r'const SETTINGS_SECTION_IDS = \[\s*"sec-appearance",\s*"sec-den-lead",',
        )

        # applySettingsSearch hands the result to the reveal syncer after the
        # existing .settings-search-hidden toggling has run.
        self.assertIn("WolfeDenUiMode.syncSettingsSearchReveal(document, rawQuery, res)", self.html)
        self.assertLess(
            self.html.index('navBtn.classList.toggle("settings-search-hidden", !sr.visible)'),
            self.html.index("WolfeDenUiMode.syncSettingsSearchReveal(document, rawQuery, res)"),
        )

    def test_scroll_spy_skips_css_hidden_power_cards(self) -> None:
        spy_start = self.html.index("function updateSettingsNavScrollSpy()")
        spy = self.html[spy_start: self.html.index("function refreshModelPresentation()")]
        self.assertIn("getBoundingClientRect()", spy)
        self.assertIn("rect.height === 0", spy)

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


class TestUiModePhaseAPureHelpers(unittest.TestCase):
    """Pure JS helper unit tests via Node.js."""

    def test_normalize_registries_and_storage_roundtrip(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
const api = require({mod_path});

const storeMap = new Map();
const fakeStorage = {{
  getItem(k) {{ return storeMap.has(k) ? storeMap.get(k) : null; }},
  setItem(k, v) {{ storeMap.set(k, String(v)); }},
}};

const normPower = ["power", "Power", " POWER ", "advanced", "expert"].map(api.normalizeUiMode);
const normStandard = ["standard", "Standard", "", null, undefined, "cozy", "team-den", 42].map(api.normalizeUiMode);

const defaultMode = api.getStoredUiMode(fakeStorage);
api.writeUiMode("power", fakeStorage);
const afterPower = api.getStoredUiMode(fakeStorage);
const rawStored = fakeStorage.getItem(api.STORAGE_KEY);
api.writeUiMode("expert", fakeStorage);
const afterExpert = api.getStoredUiMode(fakeStorage);
api.writeUiMode("garbage", fakeStorage);
const afterGarbage = api.getStoredUiMode(fakeStorage);
const afterNullStorage = api.getStoredUiMode(null);

console.log(JSON.stringify({{
  storageKey: api.STORAGE_KEY,
  defaultModeConst: api.DEFAULT_MODE,
  normPower,
  normStandard,
  defaultMode,
  afterPower,
  rawStored,
  afterExpert,
  afterGarbage,
  afterNullStorage,
  powerSections: api.POWER_SECTION_IDS,
  standardSections: api.STANDARD_SECTION_IDS,
  revealedClass: api.REVEALED_CLASS,
  badgeClass: api.BADGE_CLASS,
  bannerId: api.BANNER_ID,
  hasToggle: typeof api.toggleUiMode,
  hasReveal: typeof api.syncSettingsSearchReveal,
  hasInit: typeof api.initUiMode,
  hasSet: typeof api.setUiMode,
  hasClear: typeof api.clearSearchReveal,
}}));
"""
        res = _run_node(script)
        self.assertEqual(res["storageKey"], "wolfeden_ui_mode")
        self.assertEqual(res["defaultModeConst"], "standard")
        self.assertEqual(res["normPower"], ["power"] * 5)
        self.assertEqual(res["normStandard"], ["standard"] * 8)

        self.assertEqual(res["defaultMode"], "standard")
        self.assertEqual(res["afterPower"], "power")
        self.assertEqual(res["rawStored"], "power")
        # Aliases normalize before persisting, so storage never sees "expert".
        self.assertEqual(res["afterExpert"], "power")
        self.assertEqual(res["afterGarbage"], "standard")
        self.assertEqual(res["afterNullStorage"], "standard")

        self.assertEqual(res["powerSections"], list(POWER_SECTION_IDS))
        self.assertEqual(
            res["standardSections"],
            ["sec-appearance", "sec-den-lead", "packAdvisorCard", "sec-quota", "sec-workspace", "sec-updates"],
        )
        self.assertEqual(res["revealedClass"], "ui-mode-search-revealed")
        self.assertEqual(res["badgeClass"], "ui-mode-search-badge")
        self.assertEqual(res["bannerId"], "settingsManagedByPackBanner")
        for key in ("hasToggle", "hasReveal", "hasInit", "hasSet", "hasClear"):
            self.assertEqual(res[key], "function", f"{key} must be exported")


class TestUiModePhaseADomController(unittest.TestCase):
    """Simulated-DOM controller lifecycle tests via Node.js."""

    def test_set_toggle_reveal_and_init_wiring(self) -> None:
        mod_path = json.dumps(str(MODULE_JS))
        script = f"""
{_DOM_HARNESS}

const api = require({mod_path});

// ---------------------------------------------------------------------------
// Simulated document tree
// ---------------------------------------------------------------------------
const idMap = new Map();
function reg(el) {{ if (el.id) idMap.set(el.id, el); return el; }}

const doc = {{
  listeners: Object.create(null),
  children: [],
  getElementById(id) {{ return idMap.get(id) || null; }},
  createElement(tag) {{ return makeEl(tag); }},
  addEventListener(type, fn) {{
    if (!this.listeners[type]) this.listeners[type] = [];
    this.listeners[type].push(fn);
  }},
  querySelector(sel) {{ return queryAll(this, sel)[0] || null; }},
  querySelectorAll(sel) {{ return queryAll(this, sel); }},
}};

const htmlEl = makeEl("HTML");
htmlEl.setAttribute("data-layout", "classic");
const bodyEl = makeEl("BODY");
doc.documentElement = htmlEl;
doc.body = bodyEl;
doc.children = [htmlEl, bodyEl];
bodyEl.parentNode = doc;

// --- #sec-appearance card (segmented control + layout) ---------------------
const appearanceCard = reg(makeEl("DIV", "sec-appearance"));
appearanceCard.className = "settings-card";
const seg = reg(makeEl("DIV", "settingsUiModeSeg"));
seg.className = "ui-mode-seg";
const btnStandard = makeEl("BUTTON"); btnStandard.className = "ui-mode-seg-btn";
btnStandard.setAttribute("data-ui-mode-btn", "standard");
const btnPower = makeEl("BUTTON"); btnPower.className = "ui-mode-seg-btn";
btnPower.setAttribute("data-ui-mode-btn", "power");
seg.appendChild(btnStandard); seg.appendChild(btnPower);
appearanceCard.appendChild(seg);
const layoutClassic = makeEl("BUTTON");
layoutClassic.setAttribute("data-appearance-layout-btn", "classic");
const layoutTeamDen = makeEl("BUTTON");
layoutTeamDen.setAttribute("data-appearance-layout-btn", "team-den");
appearanceCard.appendChild(layoutClassic); appearanceCard.appendChild(layoutTeamDen);
bodyEl.appendChild(appearanceCard);

// --- Power-tier card (#sec-naming) with an advanced row --------------------
const namingCard = reg(makeEl("DIV", "sec-naming"));
namingCard.className = "settings-card";
namingCard.setAttribute("data-ui-tier", "power");
const namingHead = makeEl("DIV"); namingHead.className = "settings-card-head";
namingHead.textContent = "Model Naming Format and Primary Ecosystem";
namingCard.appendChild(namingHead);
bodyEl.appendChild(namingCard);

// --- Simplified card (#sec-workspace): one everyday + one advanced row -----
const workspaceCard = reg(makeEl("DIV", "sec-workspace"));
workspaceCard.className = "settings-card";
const cwdRow = makeEl("DIV");
cwdRow.setAttribute("data-setting-row", "default-cwd");
cwdRow.textContent = "Default folder path";
workspaceCard.appendChild(cwdRow);
const warmRow = makeEl("DIV");
warmRow.setAttribute("data-setting-row", "warm-sessions");
warmRow.setAttribute("data-ui-tier", "power");
warmRow.textContent = "Warm persistent conversations prompt cache ttl";
workspaceCard.appendChild(warmRow);
bodyEl.appendChild(workspaceCard);

// --- Power-tier nav item ---------------------------------------------------
const nav = reg(makeEl("NAV", "settingsNav"));
nav.className = "settings-nav";
const navAppearance = makeEl("BUTTON"); navAppearance.className = "settings-nav-item";
navAppearance.setAttribute("data-settings-jump", "sec-appearance");
const navNaming = makeEl("BUTTON"); navNaming.className = "settings-nav-item";
navNaming.setAttribute("data-settings-jump", "sec-naming");
navNaming.setAttribute("data-ui-tier", "power");
nav.appendChild(navAppearance); nav.appendChild(navNaming);
bodyEl.appendChild(nav);

// --- Banner + quick toggles ------------------------------------------------
const banner = reg(makeEl("DIV", "settingsManagedByPackBanner"));
banner.setAttribute("aria-hidden", "true");
bodyEl.appendChild(banner);
const enablePowerBtn = reg(makeEl("BUTTON", "settingsEnablePowerBtn"));
bodyEl.appendChild(enablePowerBtn);

const sidebarToggle = reg(makeEl("BUTTON", "sidebarUiModeToggle"));
sidebarToggle.className = "ui-mode-quick-btn";
sidebarToggle.setAttribute("data-ui-mode-quick-toggle", "1");
const sidebarLabel = makeEl("SPAN"); sidebarLabel.className = "ui-mode-quick-label";
sidebarLabel.textContent = "Standard";
sidebarToggle.appendChild(sidebarLabel);
bodyEl.appendChild(sidebarToggle);
const mobileToggle = reg(makeEl("BUTTON", "mobileUiModeToggle"));
mobileToggle.setAttribute("data-ui-mode-quick-toggle", "1");
mobileToggle.textContent = "Standard";
bodyEl.appendChild(mobileToggle);

// --- Storage + window ------------------------------------------------------
const storeMap = new Map();
const fakeStorage = {{
  getItem(k) {{ return storeMap.has(k) ? storeMap.get(k) : null; }},
  setItem(k, v) {{ storeMap.set(k, String(v)); }},
}};

const uiModeEvents = [];
const winListeners = Object.create(null);
const fakeWin = {{
  localStorage: fakeStorage,
  CustomEvent: function (type, opts) {{ this.type = type; this.detail = opts && opts.detail; }},
  addEventListener(type, fn) {{
    if (!winListeners[type]) winListeners[type] = [];
    winListeners[type].push(fn);
  }},
  dispatch(type, ev) {{ for (const fn of (winListeners[type] || [])) fn(ev); }},
}};

// Route the module's ui-mode-changed events through both the capture list and
// any document listeners.
doc.dispatchEvent = function (ev) {{
  if (ev && ev.type === "wolfeden:ui-mode-changed") uiModeEvents.push(ev.detail && ev.detail.mode);
  for (const fn of (this.listeners[ev.type] || [])) fn(ev);
  return true;
}};

// Team Den layout stub the Appearance buttons must delegate to.
const layoutCalls = [];
let currentLayout = "classic";
fakeWin.WolfeDenTeamDenLayout = {{
  applyLayoutMode(mode, d, storage) {{
    layoutCalls.push(mode);
    currentLayout = mode;
    htmlEl.setAttribute("data-layout", mode);
    return mode;
  }},
  readLayoutMode() {{ return currentLayout; }},
}};

// ---------------------------------------------------------------------------
// 1. Boot: storage default -> standard, no flash of the wrong attribute.
// ---------------------------------------------------------------------------
const bootResult = api.initUiMode(doc, fakeWin);
const bootMode = htmlEl.getAttribute("data-ui-mode");
const bootNoPowerClass = !htmlEl.classList.contains("ui-mode-power");
const standardPressed = btnStandard.getAttribute("aria-pressed");
const powerPressed = btnPower.getAttribute("aria-pressed");
const bootQuickLabel = sidebarLabel.textContent;
const bootBannerDisplay = banner.style.display;
const bootBannerHidden = banner.getAttribute("aria-hidden");

// ---------------------------------------------------------------------------
// 2. Switching to Power: attribute + class + buttons + persistence + event.
// ---------------------------------------------------------------------------
api.setUiMode("power", doc, fakeStorage, fakeWin);
const powerMode = htmlEl.getAttribute("data-ui-mode");
const powerClassAdded = htmlEl.classList.contains("ui-mode-power");
const storedAfterPower = fakeStorage.getItem("wolfeden_ui_mode");
const powerBtnPressed = btnPower.getAttribute("aria-pressed");
const standardBtnReleased = btnStandard.getAttribute("aria-pressed");
const quickLabelPower = sidebarLabel.textContent;
const quickPressedPower = sidebarToggle.getAttribute("aria-pressed");
const bannerAfterPower = banner.style.display;
const eventsAfterPower = uiModeEvents.slice();

// ---------------------------------------------------------------------------
// 3. toggleUiMode flips back to Standard without touching theme or layout.
// ---------------------------------------------------------------------------
const themeBefore = htmlEl.getAttribute("data-theme");
const layoutBefore = htmlEl.getAttribute("data-layout");
const toggledMode = api.toggleUiMode(doc, fakeStorage, fakeWin);
const themeAfter = htmlEl.getAttribute("data-theme");
const layoutAfter = htmlEl.getAttribute("data-layout");
const storedAfterToggle = fakeStorage.getItem("wolfeden_ui_mode");
const bannerAfterToggle = banner.style.display;

// ---------------------------------------------------------------------------
// 4. Standard + search "warm": the matching advanced row reveals and its card
//    carries a 1-click Power User pill. Non-matching nodes stay filtered out.
// ---------------------------------------------------------------------------
// applySettingsSearch would have hidden these already:
cwdRow.classList.add("settings-search-hidden");     // everyday row: not a match
namingCard.classList.add("settings-search-hidden"); // power card: not a match
navNaming.classList.add("settings-search-hidden");  // its nav item: not a match
const resWarm = {{ query: "warm", isFiltered: true, matchedSections: 1, matchedRows: 1, sectionResults: {{}} }};
const revealWarm = api.syncSettingsSearchReveal(doc, "warm", resWarm);
const warmRevealed = warmRow.classList.contains("ui-mode-search-revealed");
const warmNotHidden = !warmRow.classList.contains("settings-search-hidden");
const namingNotRevealed = !namingCard.classList.contains("ui-mode-search-revealed");
const cwdRowNotRevealed = !cwdRow.classList.contains("ui-mode-search-revealed");
const navNamingNotRevealed = !navNaming.classList.contains("ui-mode-search-revealed");
const warmCardBadge = workspaceCard.querySelector(".ui-mode-search-badge");
const appearanceCardBadge = appearanceCard.querySelector(".ui-mode-search-badge");
const warmCardHasPill = Boolean(warmCardBadge);
const pillText = warmCardBadge ? warmCardBadge.textContent : "";
const bannerDuringSearch = banner.style.display;

// ---------------------------------------------------------------------------
// 5. Standard + search "naming": the power card AND its nav item reveal.
// ---------------------------------------------------------------------------
cwdRow.classList.remove("settings-search-hidden");
namingCard.classList.remove("settings-search-hidden");
navNaming.classList.remove("settings-search-hidden");
warmRow.classList.add("settings-search-hidden");
navAppearance.classList.add("settings-search-hidden");
const resNaming = {{ query: "naming", isFiltered: true, matchedSections: 1, matchedRows: 4, sectionResults: {{}} }};
const revealNaming = api.syncSettingsSearchReveal(doc, "naming", resNaming);
const namingRevealed = namingCard.classList.contains("ui-mode-search-revealed");
const navNamingRevealed = navNaming.classList.contains("ui-mode-search-revealed");
const navAppearanceNotRevealed = !navAppearance.classList.contains("ui-mode-search-revealed");
const namingCardPill = namingCard.querySelector(".ui-mode-search-badge");
const namingCardHasPill = Boolean(namingCardPill);
const warmPillDroppedOnResync = workspaceCard.querySelector(".ui-mode-search-badge") === null;

// ---------------------------------------------------------------------------
// 6. Clearing the search snaps back cleanly: no stray classes or pills.
// ---------------------------------------------------------------------------
const cleared = api.syncSettingsSearchReveal(doc, "", {{ query: "", isFiltered: false, matchedSections: 0, matchedRows: 0, sectionResults: {{}} }});
const namingRevealCleared = !namingCard.classList.contains("ui-mode-search-revealed");
const badgeCleared = namingCard.querySelector(".ui-mode-search-badge") === null;
const navNamingRevealCleared = !navNaming.classList.contains("ui-mode-search-revealed");
const bannerRestored = banner.style.display;

// ---------------------------------------------------------------------------
// 7. In Power mode a search must NOT inject reveal classes or pills.
// ---------------------------------------------------------------------------
api.setUiMode("power", doc, fakeStorage, fakeWin);
const revealInPower = api.syncSettingsSearchReveal(doc, "warm", resWarm);
const powerNoReveal = !namingCard.classList.contains("ui-mode-search-revealed");
const powerNoBadge = namingCard.querySelector(".ui-mode-search-badge") === null;
const powerBannerHidden = banner.style.display;

// ---------------------------------------------------------------------------
// 8. initUiMode wiring: segmented control, quick toggles, banner, unlock pill.
// ---------------------------------------------------------------------------
api.setUiMode("standard", doc, fakeStorage, fakeWin);
btnPower.click();
const clickToPower = htmlEl.getAttribute("data-ui-mode");
sidebarToggle.click();
const clickToStandard = htmlEl.getAttribute("data-ui-mode");
sidebarToggle.click();
const clickBackToPower = htmlEl.getAttribute("data-ui-mode");
mobileToggle.click();
const mobileClickToStandard = htmlEl.getAttribute("data-ui-mode");
enablePowerBtn.click();
const bannerBtnToPower = htmlEl.getAttribute("data-ui-mode");

// 1-click unlock from a revealed "Power User" pill.
// Reproduce the full post-search state for "warm": only the warm row matches.
warmRow.classList.remove("settings-search-hidden");
cwdRow.classList.add("settings-search-hidden");
namingCard.classList.add("settings-search-hidden");
navNaming.classList.add("settings-search-hidden");
navAppearance.classList.add("settings-search-hidden");
api.setUiMode("standard", doc, fakeStorage, fakeWin);
api.syncSettingsSearchReveal(doc, "warm", resWarm);
const unlockPill = workspaceCard.querySelector(".ui-mode-search-badge");
const diagWarmRevealed = warmRow.classList.contains("ui-mode-search-revealed");
const diagWarmHidden = warmRow.classList.contains("settings-search-hidden");
const diagCardKids = workspaceCard.children.map(c => c.className).join(" | ");
const diagRevealedNodes = queryAll(doc, ".ui-mode-search-revealed").length;
const unlockPillFound = Boolean(unlockPill);
if (unlockPill) unlockPill.click();
const unlockToPower = htmlEl.getAttribute("data-ui-mode");
const unlockClearedPill = workspaceCard.querySelector(".ui-mode-search-badge") === null;

// Appearance layout buttons delegate to WolfeDenTeamDenLayout.
api.setUiMode("standard", doc, fakeStorage, fakeWin);
layoutTeamDen.click();
const layoutAfterTeamDenClick = htmlEl.getAttribute("data-layout");
const teamDenBtnPressed = layoutTeamDen.getAttribute("aria-pressed");
const classicBtnReleased = layoutClassic.getAttribute("aria-pressed");
layoutClassic.click();
const layoutAfterClassicClick = htmlEl.getAttribute("data-layout");
const classicBtnPressed = layoutClassic.getAttribute("aria-pressed");

// Layout-mode-changed keeps the buttons in step with the header toggle.
htmlEl.setAttribute("data-layout", "team-den");
fakeWin.dispatch("wolfeden:layout-mode-changed", {{ detail: {{ mode: "team-den" }} }});
const teamDenPressedAfterEvent = layoutTeamDen.getAttribute("aria-pressed");
const classicReleasedAfterEvent = layoutClassic.getAttribute("aria-pressed");

// Idempotency: a second init must not double-bind (one toggle per click).
const beforeReinitClick = htmlEl.getAttribute("data-ui-mode");
api.initUiMode(doc, fakeWin);
sidebarToggle.click();
const afterReinitClick = htmlEl.getAttribute("data-ui-mode");
const reinitMode = htmlEl.getAttribute("data-ui-mode");

// ---------------------------------------------------------------------------
// 9. The sidebar quick toggle must not leak clicks to the Hearth card.
// ---------------------------------------------------------------------------
let hearthClicks = 0;
const hearthWrap = makeEl("DIV", "hearthCard");
bodyEl.appendChild(hearthWrap);
hearthWrap.appendChild(sidebarToggle);
hearthWrap.addEventListener("click", function () {{ hearthClicks += 1; }});
sidebarToggle.click();

console.log(JSON.stringify({{
  bootResultMode: bootResult && bootResult.mode,
  bootMode,
  bootNoPowerClass,
  standardPressed,
  powerPressed,
  bootQuickLabel,
  bootBannerDisplay,
  bootBannerHidden,
  powerMode,
  powerClassAdded,
  storedAfterPower,
  powerBtnPressed,
  standardBtnReleased,
  quickLabelPower,
  quickPressedPower,
  bannerAfterPower,
  eventsAfterPower,
  toggledMode,
  themeBefore,
  themeAfter,
  layoutBefore,
  layoutAfter,
  storedAfterToggle,
  bannerAfterToggle,
  revealWarm,
  warmRevealed,
  warmNotHidden,
  namingNotRevealed,
  cwdRowNotRevealed,
  navNamingNotRevealed,
  warmCardHasPill,
  appearanceCardHasPill: Boolean(appearanceCardBadge),
  pillText,
  bannerDuringSearch,
  revealNaming,
  namingRevealed,
  navNamingRevealed,
  navAppearanceNotRevealed,
  namingCardHasPill,
  warmPillDroppedOnResync,
  clearedRevealed: cleared.revealed,
  namingRevealCleared,
  badgeCleared,
  navNamingRevealCleared,
  bannerRestored,
  revealInPowerSearching: revealInPower.searching,
  powerNoReveal,
  powerNoBadge,
  powerBannerHidden,
  clickToPower,
  clickToStandard,
  clickBackToPower,
  mobileClickToStandard,
  bannerBtnToPower,
  unlockPillFound,
  diagWarmRevealed,
  diagWarmHidden,
  diagCardKids,
  diagRevealedNodes,
  unlockToPower,
  unlockClearedPill,
  layoutAfterTeamDenClick,
  teamDenBtnPressed,
  classicBtnReleased,
  layoutAfterClassicClick,
  classicBtnPressed,
  teamDenPressedAfterEvent,
  classicReleasedAfterEvent,
  layoutCalls,
  beforeReinitClick,
  afterReinitClick,
  reinitMode,
  hearthClicks,
}}));
"""
        res = _run_node(script)

        # 1. Boot defaults to the calm Standard mode, applied to <html>.
        self.assertEqual(res["bootResultMode"], "standard")
        self.assertEqual(res["bootMode"], "standard")
        self.assertTrue(res["bootNoPowerClass"])
        self.assertEqual(res["standardPressed"], "true")
        self.assertEqual(res["powerPressed"], "false")
        self.assertEqual(res["bootQuickLabel"], "Standard")
        self.assertEqual(res["bootBannerDisplay"], "flex")
        self.assertEqual(res["bootBannerHidden"], "false")

        # 2. Instant switch to Power.
        self.assertEqual(res["powerMode"], "power")
        self.assertTrue(res["powerClassAdded"])
        self.assertEqual(res["storedAfterPower"], "power")
        self.assertEqual(res["powerBtnPressed"], "true")
        self.assertEqual(res["standardBtnReleased"], "false")
        self.assertEqual(res["quickLabelPower"], "Power")
        self.assertEqual(res["quickPressedPower"], "true")
        self.assertEqual(res["bannerAfterPower"], "none")
        self.assertEqual(res["eventsAfterPower"], ["standard", "power"])

        # 3. Toggle back; theme and layout are untouched (full orthogonality).
        self.assertEqual(res["toggledMode"], "standard")
        self.assertEqual(res["storedAfterToggle"], "standard")
        self.assertIsNone(res["themeBefore"])
        self.assertIsNone(res["themeAfter"])
        self.assertEqual(res["layoutBefore"], "classic")
        self.assertEqual(res["layoutAfter"], "classic")
        self.assertEqual(res["bannerAfterToggle"], "flex")

        # 4. Search "warm" reveals only the matching advanced row, pill its card.
        self.assertEqual(res["revealWarm"]["searching"], True)
        self.assertGreaterEqual(res["revealWarm"]["revealed"], 1)
        self.assertTrue(res["warmRevealed"])
        self.assertTrue(res["warmNotHidden"])
        self.assertTrue(res["namingNotRevealed"])
        self.assertTrue(res["cwdRowNotRevealed"])
        self.assertTrue(res["navNamingNotRevealed"])
        self.assertTrue(res["warmCardHasPill"])
        self.assertFalse(res["appearanceCardHasPill"])
        self.assertEqual(res["pillText"], "Power User · Unlock")
        self.assertEqual(res["bannerDuringSearch"], "none")

        # 5. Search "naming" reveals the power card and its nav item.
        self.assertTrue(res["namingRevealed"])
        self.assertTrue(res["navNamingRevealed"])
        self.assertTrue(res["navAppearanceNotRevealed"])
        self.assertTrue(res["namingCardHasPill"])
        # A re-sync between different queries must not leave the old pill behind.
        self.assertTrue(res["warmPillDroppedOnResync"])

        # 6. Clearing the query snaps back with zero leftovers.
        self.assertTrue(res["namingRevealCleared"])
        self.assertTrue(res["badgeCleared"])
        self.assertTrue(res["navNamingRevealCleared"])
        self.assertEqual(res["bannerRestored"], "flex")

        # 7. Power mode never injects reveal classes or pills.
        self.assertFalse(res["revealInPowerSearching"])
        self.assertTrue(res["powerNoReveal"])
        self.assertTrue(res["powerNoBadge"])
        self.assertEqual(res["powerBannerHidden"], "none")

        # 8. Wiring: segmented control, both quick toggles, banner, unlock pill.
        self.assertEqual(res["clickToPower"], "power")
        self.assertEqual(res["clickToStandard"], "standard")
        self.assertEqual(res["clickBackToPower"], "power")
        self.assertEqual(res["mobileClickToStandard"], "standard")
        self.assertEqual(res["bannerBtnToPower"], "power")
        self.assertTrue(
            res["unlockPillFound"],
            f"unlock pill missing: revealed={res['diagWarmRevealed']} hidden={res['diagWarmHidden']} "
            f"kids={res['diagCardKids']!r} revealedNodes={res['diagRevealedNodes']}",
        )
        self.assertEqual(res["unlockToPower"], "power")
        self.assertTrue(res["unlockClearedPill"])

        # Appearance layout buttons delegate to WolfeDenTeamDenLayout.
        self.assertEqual(res["layoutAfterTeamDenClick"], "team-den")
        self.assertEqual(res["teamDenBtnPressed"], "true")
        self.assertEqual(res["classicBtnReleased"], "false")
        self.assertEqual(res["layoutAfterClassicClick"], "classic")
        self.assertEqual(res["classicBtnPressed"], "true")
        self.assertEqual(res["layoutCalls"], ["team-den", "classic"])
        self.assertEqual(res["teamDenPressedAfterEvent"], "true")
        self.assertEqual(res["classicReleasedAfterEvent"], "false")

        # Idempotent init: exactly one toggle per click.
        self.assertEqual(res["beforeReinitClick"], "standard")
        self.assertEqual(res["afterReinitClick"], "power")
        self.assertEqual(res["reinitMode"], "power")

        # Quick toggle stops propagation so the Hearth card never reacts.
        self.assertEqual(res["hearthClicks"], 0)


if __name__ == "__main__":
    unittest.main()
