"""Hermetic static-contract + live Playwright geometry tests for Bead wp-l4a.13.

Initiative wp-l4a / Bridge brg_bc03dad65b - two live visual PFP regressions
reported by CEO Dion:

FIX 1 - Chat PFP overlapping the agent name in the Team Den layout.
  alpha-self-pfp.css forces ``position: relative !important`` on every
  ``.has-aspfp-img`` node (so the portrait overlay gets a containing block).
  That blanket override beat the Team Den gutter's ``position: absolute`` and
  dropped generated-portrait avatars back into ``.msg-role-left`` flow, where
  the leftover ``left`` / ``top`` relative offsets shifted them onto
  ``.msg-sender-name``. ``css/chat-header-pfp-polish.css`` now re-asserts
  ``position: absolute !important`` for the gutter avatar slots (desktop,
  compact density and the <= 720px mobile band alike) through a
  ``#threadInner``-prefixed rule that outranks the (0,1,0) blanket rule,
  while ``overflow: hidden`` + ``border-radius: 999px`` keep clipping the
  portrait circle. Classic keeps its in-flow ``relative`` avatars with zero
  overlap.

FIX 2 - Double PFPs on Alpha sidebar cards in Team Den.
  ``decorateRowPresence`` (js/team-den-phase2.js) injects ``.td-avatar-wrap``
  while index.html's ``buildSessionButton`` also renders
  ``.epfp-sidebar-avatar`` inside ``.session-row-1`` - two PFPs per card. The
  injected wrap is canonical (alpha-self-pfp.js stamps the generated portrait
  and the ``data-aspfp-handle`` hover hook onto its monogram), so the card is
  stamped ``td-has-canonical-avatar`` and ``css/sidebar-impeccable-polish.css``
  hides the duplicate (zero DOM loss, Team-Den scoped; the ``:has()``
  fallback covers rows the class has not reached) and lays the wrap out
  inline - 36px top-level / 26px child rows, crisp unclipped presence ring -
  beside the title row, matching the Den Lead card geometry.

Covers:
1. Static contracts: the gutter absolute-positioning selector matrix (9
   combinations), the sidebar single-PFP rule set (hide / inline layout /
   monogram fill / portrait mirror), token purity (zero literal hex / rgb() /
   rgba() colors, zero external URLs), file hygiene (UTF-8, no BOM, LF), the
   ``td-has-canonical-avatar`` stamp inside ``decorateRowPresence``, and
   proof that alpha-self-pfp.js never renders a second sidebar avatar source
   (its AVATAR_SELECTOR targets ``.td-avatar-wrap .td-avatar-monogram`` only,
   ``.epfp-sidebar-avatar`` appears ZERO times file-wide, and
   ``applyLiveAvatars`` creates/appends exactly one ``img.aspfp-img``).
2. Live Playwright E2E against the hermetic WolfeDen server (tests._isolation
   sandbox, zero host state, zero skips beyond the standard playwright guard)
   across Desktop 1280x800, iPad 820x1180 and Mobile 390x844 in Dark and Warm
   Parchment Light:
   - chat rows (user / agent / assistant + the Team Den user chip) with
     ``.has-aspfp-img`` active, in Team Den default density, Team Den compact
     density and Classic: computed position "absolute" (TD gutter) /
     "relative" (Classic), ZERO avatar-to-name overlap
     (avatarRect.right <= nameRect.left), gap >= 8px desktop/iPad and >= 6px
     compact/mobile, overflow "hidden" + radius "999px" still clipping the
     portrait, and the portrait rect matching the avatar box (40/36/30px TD
     bands, 38px Classic);
   - sidebar cards (Alpha root, Pup child, standalone Beta) hydrated through
     the REAL ``enhanceSidebar`` + ``WolfeDenAlphaSelfPfp.init`` pipeline:
     strictly ONE visible avatar per ``.session-item`` (offsetWidth/Height >
     0, display/visibility), ~36px top-level / ~26px child, zero title
     overlap, crisp unclipped presence ring (11px / 9px, z-index 2), the
     generated portrait + ``data-aspfp-handle`` stamped on the monogram for
     handle-bearing rows, zero document/sidebar overflow - in Team Den and
     Classic alike;
   - Dark/Light geometry parity per viewport.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
ROOT = TESTS_DIR.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(ROOT), str(WOLFEDEN_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox, launch_chromium_hermetic  # noqa: E402

install_test_sandbox()

from tests.test_wolfeden_e2e_smoke import (  # noqa: E402
    LIGHT_THEME_INIT_SCRIPT,
    PLAYWRIGHT_AVAILABLE,
    _HermeticE2EServerMixin,
    sync_playwright,
)

CHAT_CSS = WOLFEDEN_DIR / "css" / "chat-header-pfp-polish.css"
SIDEBAR_CSS = WOLFEDEN_DIR / "css" / "sidebar-impeccable-polish.css"
ALPHA_CSS = WOLFEDEN_DIR / "css" / "alpha-self-pfp.css"
PHASE2_JS = WOLFEDEN_DIR / "js" / "team-den-phase2.js"
ALPHA_JS = WOLFEDEN_DIR / "js" / "alpha-self-pfp.js"

VIEWPORTS = (
    ("desktop", 1280, 800),
    ("ipad", 820, 1180),
    ("mobile", 390, 844),
)

# 1x1 transparent PNG - identical to the portrait data URI test_wp_l4a_8 uses.
PORTRAIT_PNG = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

# The 9 gutter selector combinations FIX 1 must cover: every Team Den row
# class x every avatar slot class, each with .has-aspfp-img.
GUTTER_ROW_SELECTORS = (".msg-user:not(.msg-decision)", ".msg-assistant", ".msg-agent")
GUTTER_AVATAR_CLASSES = (".msg-avatar", ".epfp-user-avatar", ".td-user-avatar")
GUTTER_SELECTOR_COMBOS = tuple(
    'html[data-layout="team-den"] #threadInner ' + row + " " + av + ".has-aspfp-img"
    for row in GUTTER_ROW_SELECTORS
    for av in GUTTER_AVATAR_CLASSES
)

SIDEBAR_HIDE_SELECTORS = (
    'html[data-layout="team-den"] .session-item.td-has-canonical-avatar .epfp-sidebar-avatar',
    'html[data-layout="team-den"] .session-item:has(.td-avatar-wrap) .epfp-sidebar-avatar',
)
SIDEBAR_LAYOUT_SELECTOR = 'html[data-layout="team-den"] .session-item.td-has-canonical-avatar'
SIDEBAR_ROW1_SELECTOR = SIDEBAR_LAYOUT_SELECTOR + " > .session-row-1"
SIDEBAR_FULL_WIDTH_SELECTORS = (
    SIDEBAR_LAYOUT_SELECTOR + " > .session-preview",
    SIDEBAR_LAYOUT_SELECTOR + " > .session-row-2",
)
SIDEBAR_MONOGRAM_FILL_SELECTOR = (
    'html[data-layout="team-den"] .session-item .td-avatar-wrap > .td-avatar-monogram'
)
SIDEBAR_MIRROR_NEEDLE = ":has(> .td-avatar-monogram.has-aspfp-img)"

CHAT_ROW_NUMERIC_KEYS = (
    "avatarW", "avatarH", "avClientW", "avClientH", "overlap", "gap", "imgW", "imgH", "rowPaddingLeft",
)
CHAT_ROW_EXACT_KEYS = ("hidden", "display", "position", "overflow", "radius")
SIDEBAR_ROW_NUMERIC_KEYS = (
    "avW", "avH", "overlapLabel", "gapLabel", "vOffset", "imgW", "imgH", "ringW", "visibleCount",
)
SIDEBAR_ROW_EXACT_KEYS = (
    "hasClass", "avIsWrap", "wrapDisplay", "epfpDisplay", "wrapAriaHidden", "monoHandle",
    "monoHasPortrait", "monoText", "monoOverflow", "wrapOverflow", "ringZ",
)

CHAT_COMBOS = tuple(
    (layout, density, vp_name, width, height)
    for layout, density in (
        ("team-den", ""),
        ("team-den", "compact"),
        ("classic", ""),
    )
    for vp_name, width, height in VIEWPORTS
)


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _css_blocks(css: str):
    """Flatten a stylesheet into (selectors, normalized-decls) leaf blocks.

    Media/layer wrappers are skipped by the flat ``[^{}]+{[^{}]*}`` scan; the
    inner rules keep their full selectors, which is all the contracts need.
    """
    blocks = []
    for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", _strip_css_comments(css)):
        sels = [s.strip() for s in m.group(1).split(",") if s.strip()]
        decls = " ".join(m.group(2).split())
        blocks.append((sels, decls))
    return blocks


def _block_for(blocks, selector: str):
    for sels, decls in blocks:
        if selector in sels:
            return decls
    return None


def _assert_parity(testcase, dark: dict, light: dict, numeric_keys, exact_keys, label: str) -> None:
    """Dark vs Warm Parchment Light parity: numbers within 0.5px, None-aware."""
    for key in numeric_keys:
        d, l = dark.get(key), light.get(key)
        if d is None and l is None:
            continue
        testcase.assertIsNotNone(d, f"[{label}] theme parity {key}: dark={d!r} light={l!r}")
        testcase.assertIsNotNone(l, f"[{label}] theme parity {key}: dark={d!r} light={l!r}")
        testcase.assertAlmostEqual(
            d, l, delta=0.5,
            msg=f"[{label}] theme parity broken on {key}: dark={d} light={l}",
        )
    for key in exact_keys:
        testcase.assertEqual(
            dark.get(key), light.get(key),
            msg=f"[{label}] theme parity broken on {key}: dark={dark.get(key)!r} light={light.get(key)!r}",
        )


def _chat_expected(density: str, vp_name: str):
    """(avatar_px, row_padding_left_px, min_gap_px) for one Team Den band."""
    if density == "compact":
        # Compact (1,5,1) outranks the <= 720px mobile rule (1,4,1) at all widths.
        return 30.0, 54.0, 6.0
    if vp_name == "mobile":
        return 36.0, 58.0, 6.0
    return 40.0, 68.0, 8.0


class TestWpL4a13StaticContracts(unittest.TestCase):
    """CSS/JS contracts for both fixes - no browser needed."""

    def test_chat_css_reasserts_absolute_gutter_position(self) -> None:
        blocks = _css_blocks(CHAT_CSS.read_text(encoding="utf-8"))
        abs_blocks = [
            (sels, decls) for sels, decls in blocks
            if "position: absolute !important" in decls
        ]
        self.assertEqual(
            len(abs_blocks), 1,
            "expected exactly one position:absolute !important block in chat-header-pfp-polish.css",
        )
        sels = abs_blocks[0][0]
        missing = [combo for combo in GUTTER_SELECTOR_COMBOS if combo not in sels]
        self.assertEqual(
            missing, [],
            f"gutter selectors missing from the absolute-position rule: {missing}",
        )
        for other_sels, other_decls in blocks:
            if any(".has-aspfp-img" in s and 'data-layout="team-den"' in s for s in other_sels):
                self.assertNotIn(
                    "position: relative", other_decls,
                    "a Team-Den-scoped .has-aspfp-img rule must not re-assert relative positioning",
                )

    def test_chat_css_hygiene_and_token_purity(self) -> None:
        raw = CHAT_CSS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM found in chat-header-pfp-polish.css")
        self.assertNotIn(b"\r\n", raw, "CRLF found in chat-header-pfp-polish.css")
        css = raw.decode("utf-8")
        stripped = _strip_css_comments(css)
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", stripped), "literal hex color found")
        self.assertIsNone(re.search(r"\brgba?\s*\(", stripped, re.I), "literal rgb()/rgba() found")
        self.assertIsNone(re.search(r"\bhsla?\s*\(", stripped, re.I), "literal hsl()/hsla() found")
        self.assertNotIn("url(", stripped, "url() found")
        self.assertNotIn("http://", css)
        self.assertNotIn("https://", css)
        self.assertNotIn("@import", css)
        # FIX 1 hides nothing and zeroes nothing - it only re-asserts position.
        self.assertIsNone(re.search(r"display\s*:\s*none", stripped), "chat CSS must not hide avatars")
        self.assertIsNone(re.search(r"visibility\s*:\s*hidden", stripped), "chat CSS must not hide avatars")
        self.assertIsNone(
            re.search(r"[{;\s](?:width|height)\s*:\s*0\s*[;}]", stripped),
            "chat CSS must not zero avatar boxes",
        )
        for forbidden in (
            ".epfp-sidebar-avatar", ".td-avatar-monogram", ".td-avatar-wrap",
            ".session-item", ".council-avatar",
        ):
            self.assertNotIn(forbidden, stripped, f"chat CSS must not target sidebar selector {forbidden}")

    def test_sidebar_css_single_avatar_contracts(self) -> None:
        raw = SIDEBAR_CSS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM found in sidebar-impeccable-polish.css")
        self.assertNotIn(b"\r\n", raw, "CRLF found in sidebar-impeccable-polish.css")
        css = raw.decode("utf-8")
        blocks = _css_blocks(css)

        # 1) The duplicate .epfp-sidebar-avatar hide: two separate blocks
        #    (class stamp + :has() fallback) so browsers without :has() never
        #    discard the class-stamped rule.
        hide_blocks = [
            (sels, decls) for sels, decls in blocks
            if any(s.endswith(".epfp-sidebar-avatar") for s in sels) and "display: none" in decls
        ]
        self.assertEqual(len(hide_blocks), 2, "expected separate class-stamp and :has() duplicate-hide blocks")
        found_hide_sels = {s for sels, _ in hide_blocks for s in sels}
        self.assertEqual(found_hide_sels, set(SIDEBAR_HIDE_SELECTORS))

        # 2) Inline card layout for the decorated row (Den Lead card geometry).
        layout_decls = _block_for(blocks, SIDEBAR_LAYOUT_SELECTOR)
        self.assertIsNotNone(layout_decls, "missing .td-has-canonical-avatar layout block")
        for needle in ("flex-direction: row;", "flex-wrap: wrap;", "align-items: center;", "column-gap: 0;"):
            self.assertIn(needle, layout_decls)

        # 3) .session-row-1 stays on the avatar's line even for long titles.
        row1_decls = _block_for(blocks, SIDEBAR_ROW1_SELECTOR)
        self.assertIsNotNone(row1_decls, "missing .session-row-1 block")
        self.assertIn("flex: 1 1 0%;", row1_decls)

        # 4) Preview / row-2 keep their own full-width lines.
        for sel in SIDEBAR_FULL_WIDTH_SELECTORS:
            decls = _block_for(blocks, sel)
            self.assertIsNotNone(decls, f"missing full-width block for {sel}")
            self.assertIn("flex: 1 1 100%;", decls)

        # 5) The monogram fills the wrap box so the portrait overlay has a
        #    measurable rect under .has-aspfp-img's font-size: 0.
        fill_decls = _block_for(blocks, SIDEBAR_MONOGRAM_FILL_SELECTOR)
        self.assertIsNotNone(fill_decls, "missing monogram-fill block")
        for needle in ("width: 100%;", "height: 100%;", "display: flex;",
                       "align-items: center;", "justify-content: center;"):
            self.assertIn(needle, fill_decls)

        # 6) Portrait mirror block: circular hairline halo, theme tokens only.
        mirror_blocks = [(sels, d) for sels, d in blocks if any(SIDEBAR_MIRROR_NEEDLE in s for s in sels)]
        self.assertEqual(len(mirror_blocks), 1, "expected exactly one portrait-mirror block")
        mirror_decls = mirror_blocks[0][1]
        for needle in ("border-radius: 999px;", "border-color: transparent;", "background: transparent;",
                       "box-shadow: 0 0 0 1px color-mix(in srgb, var(--border-strong)"):
            self.assertIn(needle, mirror_decls)

        # 7) The wp-l4a.7 sidebar contracts survive this bead untouched.
        for needle in ("width: 36px;", "height: 36px;", "width: 26px;", "height: 26px;",
                       ":focus-visible", "@media (prefers-reduced-motion: reduce)",
                       "@keyframes tdPresenceRingCompositor", "contain: layout style",
                       "min-height: 44px;", "overflow: visible !important;"):
            self.assertIn(needle, css, f"wp-l4a.7 needle lost: {needle}")

    def test_sidebar_css_token_purity(self) -> None:
        css = SIDEBAR_CSS.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b", css), "hardcoded hex color literal")
        self.assertIsNone(re.search(r"\brgba?\s*\(", css), "hardcoded rgb()/rgba() color literal")
        self.assertIsNone(re.search(r"https?://", css), "external CDN/URL in polish CSS")
        self.assertIn("color-mix(in srgb,", css)
        self.assertIn("var(--", css)

    def test_phase2_js_stamps_canonical_avatar_class(self) -> None:
        raw = PHASE2_JS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM found in team-den-phase2.js")
        self.assertNotIn(b"\r\n", raw, "CRLF found in team-den-phase2.js")
        js = raw.decode("utf-8")
        stamp = 'itemBtn.classList.add("td-has-canonical-avatar");'
        self.assertIn(stamp, js)
        start = js.index("function decorateRowPresence")
        end = js.index("\n  function ", start + len("function decorateRowPresence"))
        body = js[start:end]
        self.assertIn(stamp, body, "the stamp must live inside decorateRowPresence")
        self.assertIn("avatarWrap && itemBtn.classList", body, "the stamp must be guarded on the injected wrap")
        node = shutil.which("node")
        if node:
            res = subprocess.run([node, "--check", str(PHASE2_JS)], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, msg=res.stderr)

    def test_alpha_js_never_renders_duplicate_sidebar_avatar(self) -> None:
        raw = ALPHA_JS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM found in alpha-self-pfp.js")
        self.assertNotIn(b"\r\n", raw, "CRLF found in alpha-self-pfp.js")
        js = raw.decode("utf-8")
        # The sidebar portrait source is the injected wrap's monogram only.
        self.assertNotIn(".epfp-sidebar-avatar", js, "alpha-self-pfp.js must not target .epfp-sidebar-avatar")
        m = re.search(r"const AVATAR_SELECTOR = \[(.*?)\]\.join", js, re.S)
        self.assertIsNotNone(m, "AVATAR_SELECTOR block not found")
        self.assertIn(".session-item[data-id] .td-avatar-wrap .td-avatar-monogram", m.group(1))
        self.assertNotIn(".epfp-sidebar-avatar", m.group(1))
        start = js.index("function applyLiveAvatars")
        end = js.index("\n  function ", start + len("function applyLiveAvatars"))
        body = js[start:end]
        self.assertEqual(body.count('d.createElement("img")'), 1, "exactly one portrait <img> creation")
        self.assertEqual(body.count("node.appendChild(img)"), 1, "exactly one portrait append")

    def test_alpha_css_blanket_overlay_rule_intact(self) -> None:
        # FIX 1 counters the blanket rule instead of editing it: the overlay
        # contract (relative anchor, clipped circular portrait) must survive.
        css = ALPHA_CSS.read_text(encoding="utf-8")
        self.assertRegex(
            css,
            r"\.has-aspfp-img\s*\{[^}]*position:\s*relative\s*!important;"
            r"[^}]*overflow:\s*hidden\s*!important;"
            r"[^}]*border-radius:\s*999px\s*!important;",
        )


CHAT_INJECT_AND_MEASURE_JS = r"""
(opts) => {
  try {
    const html = document.documentElement;
    html.setAttribute("data-layout", opts.layout);
    if (opts.density) { html.setAttribute("data-density", opts.density); }
    else { html.removeAttribute("data-density"); }
    const inner = document.getElementById("threadInner");
    if (!inner) return { error: "no #threadInner" };
    const png = "__PORTRAIT_PNG__";
    const mk = (id, rowCls, avCls, name) => {
      const row = document.createElement("div");
      row.className = rowCls;
      row.id = id;
      row.innerHTML =
        '<div class="msg-role"><span class="msg-role-left">' +
        '<span class="' + avCls + ' has-aspfp-img"><img class="aspfp-img" alt="" aria-hidden="true" src="' + png + '"></span>' +
        '<span class="msg-sender-name">' + name + "</span>" +
        "</span>" +
        '<span class="msg-role-right"><span class="ts">10:23</span></span></div>' +
        '<div class="md"><p>Portrait row.</p></div>';
      inner.appendChild(row);
    };
    mk("l4a13-user", "msg-user", "epfp-avatar is-emoji msg-avatar epfp-user-avatar is-editable", "You");
    mk("l4a13-agent", "msg-agent kind-agent", "epfp-avatar is-emoji msg-avatar msg-agent-avatar kind-agent", "Wolfe");
    mk("l4a13-assistant", "msg-assistant", "epfp-avatar is-initial msg-avatar fam-claude", "Assistant");
    mk("l4a13-tduser", "msg-user", "msg-avatar td-user-avatar", "You");
    const measureRow = (id) => {
      const row = document.getElementById(id);
      if (!row) return { error: "missing row " + id };
      const av = row.querySelector(".msg-role-left .has-aspfp-img");
      if (!av) return { error: "missing avatar " + id };
      const img = av.querySelector(".aspfp-img");
      const name = row.querySelector(".msg-sender-name");
      const ra = av.getBoundingClientRect();
      const cs = getComputedStyle(av);
      const rowCs = getComputedStyle(row);
      if (ra.width === 0 || ra.height === 0) {
        return { hidden: true, display: cs.display, position: null, overflow: null, radius: null,
                 avatarW: null, avatarH: null, avClientW: null, avClientH: null,
                 overlap: null, gap: null, imgW: null, imgH: null,
                 rowPaddingLeft: null };
      }
      const rn = name.getBoundingClientRect();
      const ri = img ? img.getBoundingClientRect() : null;
      return { hidden: false, display: cs.display, position: cs.position, overflow: cs.overflow,
               radius: cs.borderRadius, avatarW: ra.width, avatarH: ra.height,
               avClientW: av.clientWidth, avClientH: av.clientHeight,
               overlap: ra.right - rn.left, gap: rn.left - ra.right,
               imgW: ri ? ri.width : null, imgH: ri ? ri.height : null,
               rowPaddingLeft: parseFloat(rowCs.paddingLeft) || 0 };
    };
    return {
      user: measureRow("l4a13-user"),
      agent: measureRow("l4a13-agent"),
      assistant: measureRow("l4a13-assistant"),
      tduser: measureRow("l4a13-tduser"),
      docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      theme: html.getAttribute("data-theme") || "",
      layout: opts.layout,
      density: opts.density || ""
    };
  } catch (err) { return { error: String((err && err.message) || err) }; }
}
""".replace("__PORTRAIT_PNG__", PORTRAIT_PNG)

SIDEBAR_INJECT_AND_MEASURE_JS = r"""
(opts) => {
  try {
    const html = document.documentElement;
    html.setAttribute("data-layout", opts.layout);
    html.removeAttribute("data-density");
    const sb = document.getElementById("appSidebar");
    if (sb && window.innerWidth <= 900) {
      sb.classList.add("open");
      sb.classList.add("is-open");
      document.body.classList.add("sidebar-open");
      document.body.classList.add("mobile-sidebar-open");
    }
    const list = document.getElementById("sessionList");
    if (!list) return { error: "no #sessionList" };
    const png = "__PORTRAIT_PNG__";
    const SESSIONS = [
      { id: "e2e-l4a13-root", display_title: "Alpha Root Row", status: "working", role: "alpha", alpha_handle: "e2ewolfe" },
      { id: "e2e-l4a13-child", display_title: "Pup Child Row", status: "online", role: "pup", alpha_handle: "e2epup" },
      { id: "e2e-l4a13-plain", display_title: "Plain Beta Row", status: "idle", role: "beta" }
    ];
    const ALPHAS = [
      { handle: "e2ewolfe", name: "E2E Wolfe", avatar_url: png, avatar_prompt: "A calm wolf engineer portrait, drawn in ink." },
      { handle: "e2epup", name: "E2E Pup", avatar_url: png, avatar_prompt: "A small pup tester portrait, drawn in ink." }
    ];
    list.setAttribute("data-td-enhanced", "1");
    list.innerHTML = "";
    // Mirror the real renderNode structure (index.html): a classless outer
    // wrapper holds div.session-row-wrap (tree-toggle + button.session-item)
    // with div.tree-children as its SIBLING. tree-children must never go
    // inside the wrap - .session-row-wrap is display:flex, so a nested
    // tree-children becomes a competing flex item and squeezes the button.
    const mkNode = (sid, tier, title, withKids, withPreview) => {
      const nodeWrap = document.createElement("div");
      const rowWrap = document.createElement("div");
      rowWrap.className = "session-row-wrap tier-" + tier;
      if (withKids) {
        const toggle = document.createElement("button");
        toggle.type = "button";
        toggle.className = "tree-toggle";
        toggle.setAttribute("aria-label", "Toggle child threads");
        toggle.textContent = "▾";
        rowWrap.appendChild(toggle);
      } else {
        const spacer = document.createElement("span");
        spacer.className = "tree-spacer";
        rowWrap.appendChild(spacer);
      }
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "session-item tier-" + tier;
      btn.setAttribute("data-id", sid);
      let innerHtml = '<div class="session-row-1">' +
        '<span class="status-dot"></span>' +
        '<span class="epfp-sidebar-avatar is-emoji" aria-hidden="true">\u{1F43A}</span>' +
        '<span class="session-label" title="' + title + '">' + title + "</span></div>";
      if (withPreview) innerHtml += '<div class="session-preview" title="Preview line">Preview line</div>';
      innerHtml += '<div class="session-row-2"><span class="session-time" title="just now">just now</span></div>';
      btn.innerHTML = innerHtml;
      rowWrap.appendChild(btn);
      nodeWrap.appendChild(rowWrap);
      let kids = null;
      if (withKids) {
        kids = document.createElement("div");
        kids.className = "tree-children tier-guide-" + tier;
        nodeWrap.appendChild(kids);
      }
      return { nodeWrap: nodeWrap, btn: btn, kids: kids };
    };
    const root = mkNode("e2e-l4a13-root", "alpha", "Alpha Root Row", true, true);
    list.appendChild(root.nodeWrap);
    const child = mkNode("e2e-l4a13-child", "guide-alpha", "Pup Child Row", false, false);
    root.kids.appendChild(child.nodeWrap);
    const plain = mkNode("e2e-l4a13-plain", "beta", "Plain Beta Row", false, true);
    list.appendChild(plain.nodeWrap);
    if (opts.layout !== "team-den") {
      // Classic isolation probe: a stale TD wrap must stay display:none so
      // only the in-flow .epfp-sidebar-avatar shows in Classic.
      const stale = document.createElement("span");
      stale.className = "td-avatar-wrap";
      stale.setAttribute("aria-hidden", "true");
      stale.innerHTML = '<span class="td-avatar-monogram">AR</span><span class="td-presence-ring state-working"></span>';
      root.btn.insertBefore(stale, root.btn.firstChild || null);
    }
    const res = window.WolfeDenTeamDenPhase2.enhanceSidebar(
      document,
      { getSessions: function () { return SESSIONS; } },
      window.localStorage
    );
    const initOk = window.WolfeDenAlphaSelfPfp.init({
      config: { alpha_auto_pfp_enabled: true },
      alphas: ALPHAS,
      getState: function () { return { sessions: SESSIONS, alphas: ALPHAS }; },
      skipFetch: true
    });
    const visible = (el) => Boolean(el) && el.offsetWidth > 0 && el.offsetHeight > 0 &&
      getComputedStyle(el).display !== "none" && getComputedStyle(el).visibility !== "hidden";
    const measureItem = (btn) => {
      if (!btn) return { error: "missing session item" };
      const wrap = btn.querySelector(".td-avatar-wrap");
      const epfp = btn.querySelector(".epfp-sidebar-avatar");
      const label = btn.querySelector(".session-label");
      const row1 = btn.querySelector(".session-row-1");
      const visWrap = visible(wrap);
      const visEpfp = visible(epfp);
      const av = visWrap ? wrap : (visEpfp ? epfp : null);
      const mono = wrap ? wrap.querySelector(".td-avatar-monogram") : null;
      const ring = wrap ? wrap.querySelector(".td-presence-ring") : null;
      const img = mono ? mono.querySelector(".aspfp-img") : null;
      const ra = av ? av.getBoundingClientRect() : null;
      const rl = label ? label.getBoundingClientRect() : null;
      const r1 = row1 ? row1.getBoundingClientRect() : null;
      const csWrap = wrap ? getComputedStyle(wrap) : null;
      const csEpfp = epfp ? getComputedStyle(epfp) : null;
      const csMono = mono ? getComputedStyle(mono) : null;
      const csRing = ring ? getComputedStyle(ring) : null;
      const ri = img ? img.getBoundingClientRect() : null;
      return {
        hasClass: btn.classList.contains("td-has-canonical-avatar"),
        visibleCount: (visWrap ? 1 : 0) + (visEpfp ? 1 : 0),
        avIsWrap: Boolean(visWrap),
        avW: ra ? ra.width : null,
        avH: ra ? ra.height : null,
        overlapLabel: (ra && rl) ? ra.right - rl.left : null,
        gapLabel: (ra && rl) ? rl.left - ra.right : null,
        vOffset: (ra && r1) ? Math.abs((ra.top + ra.bottom) / 2 - (r1.top + r1.bottom) / 2) : null,
        wrapDisplay: csWrap ? csWrap.display : null,
        epfpDisplay: csEpfp ? csEpfp.display : null,
        wrapAriaHidden: wrap ? wrap.getAttribute("aria-hidden") : null,
        monoHandle: mono ? mono.getAttribute("data-aspfp-handle") : null,
        monoHasPortrait: mono ? mono.classList.contains("has-aspfp-img") : false,
        monoText: mono ? String(mono.textContent || "").trim() : "",
        monoOverflow: csMono ? csMono.overflow : null,
        imgW: ri ? ri.width : null,
        imgH: ri ? ri.height : null,
        ringW: csRing ? parseFloat(csRing.width) || 0 : null,
        ringZ: csRing ? csRing.zIndex : null,
        wrapOverflow: csWrap ? csWrap.overflow : null
      };
    };
    return {
      enhanceActive: Boolean(res && res.active),
      enhanceDirect: res ? res.direct : null,
      initOk: Boolean(initOk),
      root: measureItem(root.btn),
      child: measureItem(child.btn),
      plain: measureItem(plain.btn),
      docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
      sbOverflowX: (function () {
        const s = document.getElementById("appSidebar");
        return s ? s.scrollWidth - s.clientWidth : 0;
      })(),
      theme: html.getAttribute("data-theme") || "",
      layout: opts.layout
    };
  } catch (err) { return { error: String((err && err.message) || err) }; }
}
""".replace("__PORTRAIT_PNG__", PORTRAIT_PNG)


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestWpL4a13PlaywrightE2E(_HermeticE2EServerMixin, unittest.TestCase):
    """Rendered geometry for both fixes across viewports and themes."""

    def _assert_chat_combo(self, geo, layout, density, vp_name, theme, label) -> None:
        self.assertIsInstance(geo, dict, f"[{label}] no measurement returned")
        self.assertIsNone(geo.get("error"), f"[{label}] injection failed: {geo.get('error')}")
        self.assertEqual(geo.get("theme"), theme, f"[{label}] wrong theme applied")
        self.assertEqual(geo.get("layout"), layout, f"[{label}] wrong layout applied")
        self.assertEqual(geo.get("density"), density, f"[{label}] wrong density applied")
        if layout == "team-den":
            exp_av, exp_pad, min_gap = _chat_expected(density, vp_name)
        else:
            exp_av, exp_pad, min_gap = 38.0, None, 8.0
        want_pos = "absolute" if layout == "team-den" else "relative"
        for row_key in ("user", "agent", "assistant"):
            row = geo[row_key]
            self.assertNotIn("error", row, f"[{label}] {row_key}: {row}")
            self.assertFalse(row["hidden"], f"[{label}] {row_key} avatar not rendered")
            self.assertEqual(row["position"], want_pos, f"[{label}] {row_key} computed position")
            self.assertEqual(row["overflow"], "hidden", f"[{label}] {row_key} portrait not clipped")
            self.assertEqual(row["radius"], "999px", f"[{label}] {row_key} portrait not circular")
            self.assertAlmostEqual(row["avatarW"], exp_av, delta=0.5, msg=f"[{label}] {row_key} avatar width")
            self.assertAlmostEqual(row["avatarH"], exp_av, delta=0.5, msg=f"[{label}] {row_key} avatar height")
            self.assertLessEqual(row["overlap"], 0.5, f"[{label}] {row_key} avatar overlaps the sender name")
            self.assertGreaterEqual(row["gap"], min_gap - 0.5, f"[{label}] {row_key} avatar-to-name gap")
            if exp_pad is not None:
                self.assertAlmostEqual(
                    row["rowPaddingLeft"], exp_pad, delta=0.5,
                    msg=f"[{label}] {row_key} row padding-left (gutter band)",
                )
            self.assertIsNotNone(row["imgW"], f"[{label}] {row_key} portrait overlay missing")
            # inset: 0 + width/height 100% fill the avatar's PADDING box (the
            # border-box minus its 1px border), and overflow: hidden + the 999px
            # radius keep it inside the avatar box: the portrait must never be
            # wider/taller than the border-box rect nor smaller than the padding box.
            self.assertLessEqual(
                row["imgW"], row["avatarW"] + 0.5,
                msg=f"[{label}] {row_key} portrait wider than the avatar box (clipping broken)",
            )
            self.assertLessEqual(
                row["imgH"], row["avatarH"] + 0.5,
                msg=f"[{label}] {row_key} portrait taller than the avatar box (clipping broken)",
            )
            self.assertAlmostEqual(
                row["imgW"], row["avClientW"], delta=1.0,
                msg=f"[{label}] {row_key} portrait rect vs avatar padding box (width)",
            )
            self.assertAlmostEqual(
                row["imgH"], row["avClientH"], delta=1.0,
                msg=f"[{label}] {row_key} portrait rect vs avatar padding box (height)",
            )
        tduser = geo["tduser"]
        self.assertNotIn("error", tduser, f"[{label}] tduser: {tduser}")
        if layout == "team-den":
            self.assertFalse(tduser["hidden"], f"[{label}] tduser avatar not rendered in Team Den")
            self.assertEqual(tduser["position"], "absolute", f"[{label}] tduser computed position")
            self.assertEqual(tduser["overflow"], "hidden", f"[{label}] tduser portrait not clipped")
            self.assertEqual(tduser["radius"], "999px", f"[{label}] tduser portrait not circular")
            self.assertLessEqual(tduser["overlap"], 0.5, f"[{label}] tduser avatar overlaps the sender name")
            self.assertGreaterEqual(tduser["gap"], min_gap - 0.5, f"[{label}] tduser avatar-to-name gap")
        else:
            self.assertTrue(tduser["hidden"], f"[{label}] .td-user-avatar must stay hidden in Classic")
            self.assertEqual(tduser["display"], "none", f"[{label}] tduser display")
        self.assertLessEqual(geo["docOverflow"], 1, f"[{label}] horizontal overflow: {geo['docOverflow']}px")

    def test_chat_gutter_overlap_matrix(self) -> None:
        results: dict[str, dict] = {}
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                for layout, density, vp_name, width, height in CHAT_COMBOS:
                    for theme in ("dark", "light"):
                        label = f"{layout}/{density or 'default'}/{theme}/{vp_name}"
                        context = browser.new_context(viewport={"width": width, "height": height})
                        if theme == "light":
                            context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                        page = context.new_page()
                        page_errors: list[str] = []
                        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                        try:
                            page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                            page.wait_for_selector("#threadInner", state="attached", timeout=20000)
                            page.wait_for_timeout(300)
                            geo = page.evaluate(
                                CHAT_INJECT_AND_MEASURE_JS,
                                {"layout": layout, "density": density},
                            )
                        finally:
                            context.close()
                        self.assertEqual(page_errors, [], f"[{label}] pageerrors: {page_errors}")
                        self._assert_chat_combo(geo, layout, density, vp_name, theme, label)
                        results[label] = geo
            finally:
                browser.close()

        for layout, density, vp_name, _w, _h in CHAT_COMBOS:
            base = f"{layout}/{density or 'default'}/{vp_name}"
            dark = results[f"{layout}/{density or 'default'}/dark/{vp_name}"]
            light = results[f"{layout}/{density or 'default'}/light/{vp_name}"]
            for row_key in ("user", "agent", "assistant", "tduser"):
                _assert_parity(
                    self, dark[row_key], light[row_key],
                    CHAT_ROW_NUMERIC_KEYS, CHAT_ROW_EXACT_KEYS, f"{base}/{row_key}",
                )
            _assert_parity(self, dark, light, ("docOverflow",), ("layout", "density"), base)

    def _assert_sidebar_combo(self, geo, layout, vp_name, theme, label) -> None:
        self.assertIsInstance(geo, dict, f"[{label}] no measurement returned")
        self.assertIsNone(geo.get("error"), f"[{label}] injection failed: {geo.get('error')}")
        self.assertEqual(geo.get("theme"), theme, f"[{label}] wrong theme applied")
        self.assertEqual(geo.get("layout"), layout, f"[{label}] wrong layout applied")
        self.assertLessEqual(geo["docOverflow"], 1, f"[{label}] document overflow: {geo['docOverflow']}px")
        self.assertLessEqual(geo["sbOverflowX"], 1, f"[{label}] sidebar overflow-x: {geo['sbOverflowX']}px")
        if layout == "team-den":
            self.assertTrue(geo["enhanceActive"], f"[{label}] enhanceSidebar not active in Team Den")
            self.assertEqual(geo["enhanceDirect"], 3, f"[{label}] enhanceSidebar direct count")
            self.assertTrue(geo["initOk"], f"[{label}] WolfeDenAlphaSelfPfp.init did not confirm")
            for sid in ("root", "child", "plain"):
                item = geo[sid]
                self.assertNotIn("error", item, f"[{label}] {sid}: {item}")
                self.assertTrue(item["hasClass"], f"[{label}] {sid}: td-has-canonical-avatar not stamped")
                self.assertEqual(item["visibleCount"], 1, f"[{label}] {sid}: not exactly ONE visible avatar")
                self.assertTrue(item["avIsWrap"], f"[{label}] {sid}: visible avatar is not the canonical wrap")
                # Flex-item blockification: the base inline-flex computes to
                # "flex" inside .session-item; what matters is that the wrap
                # renders (not "none") as the single visible avatar.
                self.assertIn(
                    item["wrapDisplay"], ("inline-flex", "flex"),
                    f"[{label}] {sid}: wrap display {item['wrapDisplay']!r}",
                )
                self.assertEqual(item["epfpDisplay"], "none", f"[{label}] {sid}: duplicate must be hidden, not removed")
                self.assertEqual(item["wrapAriaHidden"], "true", f"[{label}] {sid}: wrap aria-hidden")
                self.assertEqual(item["wrapOverflow"], "visible", f"[{label}] {sid}: wrap must not clip the ring")
                self.assertEqual(item["ringZ"], "2", f"[{label}] {sid}: ring z-index")
                self.assertLessEqual(item["overlapLabel"], 0.5, f"[{label}] {sid}: avatar overlaps the title")
                self.assertGreaterEqual(item["gapLabel"], 8.0, f"[{label}] {sid}: avatar-to-title gap")
                self.assertLessEqual(item["vOffset"], 2.5, f"[{label}] {sid}: avatar not centered on the title row")
            root, child, plain = geo["root"], geo["child"], geo["plain"]
            self.assertAlmostEqual(root["avW"], 36.0, delta=0.5, msg=f"[{label}] root avatar width")
            self.assertAlmostEqual(root["avH"], 36.0, delta=0.5, msg=f"[{label}] root avatar height")
            self.assertAlmostEqual(child["avW"], 26.0, delta=0.5, msg=f"[{label}] child avatar width")
            self.assertAlmostEqual(child["avH"], 26.0, delta=0.5, msg=f"[{label}] child avatar height")
            self.assertAlmostEqual(plain["avW"], 36.0, delta=0.5, msg=f"[{label}] plain avatar width")
            self.assertAlmostEqual(plain["avH"], 36.0, delta=0.5, msg=f"[{label}] plain avatar height")
            # Generated portrait + hover hook land on the monogram of handle rows.
            self.assertEqual(root["monoHandle"], "e2ewolfe", f"[{label}] root data-aspfp-handle")
            self.assertTrue(root["monoHasPortrait"], f"[{label}] root monogram has no portrait")
            self.assertEqual(child["monoHandle"], "e2epup", f"[{label}] child data-aspfp-handle")
            self.assertTrue(child["monoHasPortrait"], f"[{label}] child monogram has no portrait")
            self.assertIsNone(plain["monoHandle"], f"[{label}] plain row must not resolve a handle")
            self.assertFalse(plain["monoHasPortrait"], f"[{label}] plain row must not get a portrait")
            self.assertTrue(plain["monoText"], f"[{label}] plain monogram text lost")
            self.assertEqual(root["monoOverflow"], "hidden", f"[{label}] root portrait not clipped circularly")
            self.assertEqual(child["monoOverflow"], "hidden", f"[{label}] child portrait not clipped circularly")
            self.assertEqual(plain["monoOverflow"], "visible", f"[{label}] plain monogram overflow")
            # Portrait rect: wrap content box (36/26 minus the 1px border), never bigger.
            self.assertGreaterEqual(root["imgW"], 30.0, f"[{label}] root portrait too small")
            self.assertLessEqual(root["imgW"], root["avW"] + 0.5, f"[{label}] root portrait too large")
            self.assertGreaterEqual(child["imgW"], 20.0, f"[{label}] child portrait too small")
            self.assertLessEqual(child["imgW"], child["avW"] + 0.5, f"[{label}] child portrait too large")
            self.assertIsNone(plain["imgW"], f"[{label}] plain row must not render an img")
            # Crisp unclipped presence rings: 11px top-level, 9px child rows.
            self.assertAlmostEqual(root["ringW"], 11.0, delta=0.5, msg=f"[{label}] root ring width")
            self.assertAlmostEqual(child["ringW"], 9.0, delta=0.5, msg=f"[{label}] child ring width")
            self.assertAlmostEqual(plain["ringW"], 11.0, delta=0.5, msg=f"[{label}] plain ring width")
        else:
            self.assertFalse(geo["enhanceActive"], f"[{label}] enhanceSidebar must stay inactive in Classic")
            self.assertEqual(geo["enhanceDirect"], 0, f"[{label}] Classic direct count")
            for sid in ("root", "child", "plain"):
                item = geo[sid]
                self.assertNotIn("error", item, f"[{label}] {sid}: {item}")
                self.assertFalse(item["hasClass"], f"[{label}] {sid}: stamp must not appear in Classic")
                self.assertEqual(item["visibleCount"], 1, f"[{label}] {sid}: not exactly ONE visible avatar")
                self.assertFalse(item["avIsWrap"], f"[{label}] {sid}: Classic must show .epfp-sidebar-avatar")
                self.assertNotEqual(item["epfpDisplay"], "none", f"[{label}] {sid}: epfp hidden in Classic")
                self.assertAlmostEqual(item["avW"], 26.0, delta=0.5, msg=f"[{label}] {sid} avatar width")
                self.assertAlmostEqual(item["avH"], 26.0, delta=0.5, msg=f"[{label}] {sid} avatar height")
                self.assertLessEqual(item["overlapLabel"], 0.5, f"[{label}] {sid}: avatar overlaps the title")
                self.assertGreaterEqual(item["gapLabel"], 6.0, f"[{label}] {sid}: avatar-to-title gap")
                self.assertLessEqual(item["vOffset"], 2.5, f"[{label}] {sid}: avatar not centered")
            self.assertEqual(geo["root"]["wrapDisplay"], "none", f"[{label}] stale TD wrap must stay hidden in Classic")
            self.assertIsNone(geo["child"]["wrapDisplay"], f"[{label}] child has no wrap in Classic")
            self.assertIsNone(geo["plain"]["wrapDisplay"], f"[{label}] plain has no wrap in Classic")

    def test_sidebar_single_avatar_matrix(self) -> None:
        results: dict[str, dict] = {}
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                for layout in ("team-den", "classic"):
                    for vp_name, width, height in VIEWPORTS:
                        for theme in ("dark", "light"):
                            label = f"{layout}/{theme}/{vp_name}"
                            context = browser.new_context(viewport={"width": width, "height": height})
                            if theme == "light":
                                context.add_init_script(LIGHT_THEME_INIT_SCRIPT)
                            page = context.new_page()
                            page_errors: list[str] = []
                            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
                            try:
                                page.goto(self.base_url + "/", wait_until="domcontentloaded", timeout=30000)
                                page.wait_for_selector("#sessionList", state="attached", timeout=20000)
                                page.wait_for_function(
                                    "() => Boolean(window.WolfeDenTeamDenPhase2 && window.WolfeDenAlphaSelfPfp"
                                    " && typeof window.WolfeDenTeamDenPhase2.enhanceSidebar === 'function'"
                                    " && typeof window.WolfeDenAlphaSelfPfp.init === 'function')",
                                    timeout=8000,
                                )
                                page.wait_for_timeout(300)
                                geo = page.evaluate(SIDEBAR_INJECT_AND_MEASURE_JS, {"layout": layout})
                            finally:
                                context.close()
                            self.assertEqual(page_errors, [], f"[{label}] pageerrors: {page_errors}")
                            self._assert_sidebar_combo(geo, layout, vp_name, theme, label)
                            results[label] = geo
            finally:
                browser.close()

        for layout in ("team-den", "classic"):
            for vp_name, _w, _h in VIEWPORTS:
                dark = results[f"{layout}/dark/{vp_name}"]
                light = results[f"{layout}/light/{vp_name}"]
                _assert_parity(
                    self, dark, light,
                    ("docOverflow", "sbOverflowX", "enhanceDirect"),
                    ("enhanceActive", "initOk", "layout"),
                    f"{layout}/{vp_name}",
                )
                for row_key in ("root", "child", "plain"):
                    _assert_parity(
                        self, dark[row_key], light[row_key],
                        SIDEBAR_ROW_NUMERIC_KEYS, SIDEBAR_ROW_EXACT_KEYS,
                        f"{layout}/{vp_name}/{row_key}",
                    )


if __name__ == "__main__":
    unittest.main()