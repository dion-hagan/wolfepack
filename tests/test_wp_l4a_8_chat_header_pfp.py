"""Hermetic tests for Bead wp-l4a.8 (Bridge brg_982dcaf74f part 1).

Chat & thread-header PFP polish: generated avatars were 22px in chat rows and
28px in the thread header — too small to read facial detail at 100% zoom. The
new ``packages/wolfeden/css/chat-header-pfp-polish.css`` scales them to 38px
(36px header avatar at <= 640px), widens avatar-to-name spacing to 10px, and
raises the sender name to 14px.

Covers:
1. Static contracts on the new stylesheet: file hygiene (UTF-8, no BOM, LF),
   token purity (ZERO literal hex / rgb() / rgba() / hsl(), ZERO external
   URLs — colors stay var(--...) base rules only), and the CEO spec values
   (38px / 36px / 14px / 10px gap / object-position: center 20% / 10px radius /
   999px portrait).
2. ``index.html`` wiring: exactly one <link> for the sheet, placed directly
   after alpha-self-pfp.css (+1 line, Monolith Freeze §22), and ZERO DOM loss —
   every chat-header / avatar landmark and JS wiring point the polish depends
   on is still present.
3. Live Playwright E2E against the hermetic WolfeDen server (tests._isolation
   sandbox) across Desktop 1360x860, iPad 1024x768 and iPhone 390x844 in both
   Dark and Warm Parchment Light themes, measuring rendered
   getBoundingClientRect() / getComputedStyle() on faithful synthetic rows:
   - .msg-avatar.epfp-avatar / .epfp-user-avatar / .epfp-header-avatar render
     in [36, 40] px on desktop/iPad and >= 34 px on iPhone (header 36px at
     <= 640px);
   - .msg-sender-name fontSize in [13.5, 15] px at weight 650;
   - .msg-role-left gap >= 10px, .msg-role margin-bottom 10px;
   - portrait overlay (.has-aspfp-img) circular 999px with object-fit: cover
     and object-position: center 20%;
   - zero horizontal overflow (scrollWidth - clientWidth <= 1) and zero
     pageerrors;
   - Dark/Light geometry parity per viewport.

Sidebar avatar files (sidebar-impeccable-polish.css, emoji-pfp-picker.css,
alpha-self-pfp.css) belong to the parallel wp-l4a.7 bead and are never edited
or asserted-on beyond their <link> tags staying wired.
"""

from __future__ import annotations

import pathlib
import re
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

INDEX_HTML = WOLFEDEN_DIR / "index.html"
POLISH_CSS = WOLFEDEN_DIR / "css" / "chat-header-pfp-polish.css"

POLISH_LINK = '<link rel="stylesheet" href="/css/chat-header-pfp-polish.css">'
ALPHA_SELF_PFP_LINK = '<link rel="stylesheet" href="/css/alpha-self-pfp.css">'

VIEWPORTS = (
    ("desktop", 1360, 860),
    ("ipad", 1024, 768),
    ("iphone", 390, 844),
)

# Geometry keys that must be identical between Dark and Light per viewport.
PARITY_KEYS = (
    "userW", "userH", "agentW", "agentH", "assistantW", "assistantH",
    "headerW", "headerH", "portraitW", "portraitH", "avatarToNameGap",
    "nameSize", "nameWeight", "roleLeftGap", "roleMarginBottom",
    "emojiSize", "initialSize", "headerEmojiSize", "headerMarginRight",
    "docOverflow",
)


def _strip_css_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


class TestChatHeaderPfpStaticContracts(unittest.TestCase):
    """Token purity, spec values, index.html wiring and zero DOM loss."""

    def test_css_file_hygiene_utf8_no_bom_lf(self) -> None:
        self.assertTrue(POLISH_CSS.is_file(), f"missing {POLISH_CSS}")
        raw = POLISH_CSS.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM found in chat-header-pfp-polish.css")
        self.assertNotIn(b"\r\n", raw, "CRLF found in chat-header-pfp-polish.css")
        raw.decode("utf-8")  # must not raise

    def test_css_token_purity_zero_color_literals_zero_urls(self) -> None:
        css = POLISH_CSS.read_text(encoding="utf-8")
        stripped = _strip_css_comments(css)
        self.assertIsNone(
            re.search(r"#[0-9a-fA-F]{3,8}\b", stripped),
            "literal hex color found in chat-header-pfp-polish.css",
        )
        self.assertIsNone(
            re.search(r"\brgba?\s*\(", stripped, re.I),
            "literal rgb()/rgba() found in chat-header-pfp-polish.css",
        )
        self.assertIsNone(
            re.search(r"\bhsla?\s*\(", stripped, re.I),
            "literal hsl()/hsla() found in chat-header-pfp-polish.css",
        )
        self.assertNotIn("url(", stripped, "external url() found in chat-header-pfp-polish.css")
        self.assertNotIn("http://", css)
        self.assertNotIn("https://", css)
        self.assertNotIn("//fonts.", css)
        self.assertNotIn("@import", css)

    def test_css_never_hides_or_collapses_chat_dom(self) -> None:
        # The polish must scale avatars, never zero them out or hide rows.
        stripped = _strip_css_comments(POLISH_CSS.read_text(encoding="utf-8"))
        self.assertNotIn("display: none", stripped)
        self.assertNotIn("display:none", stripped)
        self.assertNotIn("visibility: hidden", stripped)
        self.assertNotIn("visibility:hidden", stripped)
        # A bare `width: 0` / `height: 0` declaration would collapse a node.
        # `min-width: 0` (the flex ellipsis pattern on .msg-sender-name) is
        # legitimate, so match declarations that start a value only — the
        # character before `width`/`height` must be a brace, semicolon or
        # whitespace, never a hyphen.
        self.assertIsNone(
            re.search(r"[{;\s]width:\s*0\b", stripped),
            "bare `width: 0` declaration found in chat-header-pfp-polish.css",
        )
        self.assertIsNone(
            re.search(r"[{;\s]height:\s*0\b", stripped),
            "bare `height: 0` declaration found in chat-header-pfp-polish.css",
        )

    def test_css_encodes_ceo_spec_values(self) -> None:
        stripped = _strip_css_comments(POLISH_CSS.read_text(encoding="utf-8"))
        for needle in (
            "width: 38px",            # chat + header avatar scale-up (Classic)
            "height: 38px",
            "min-width: 38px",
            "width: 36px",            # compact-mobile header + Team Den mobile avatar
            "width: 40px",            # Team Den desktop/iPad avatar
            "height: 40px",
            "min-width: 40px",
            "width: 30px",            # Team Den compact avatar
            "height: 30px",
            "min-width: 30px",
            "padding-left: 68px",     # Team Den desktop/iPad gutter (14 + 40 + 14 gap)
            "padding-left: 54px",     # Team Den compact gutter (12 + 30 + 12 gap)
            "padding-left: 58px",     # Team Den mobile gutter (10 + 36 + 12 gap)
            "border-radius: 10px",    # crisp rounded-square fallback (Classic)
            "border-radius: 12px",    # crisp rounded-square fallback (Team Den)
            "border-radius: 999px",   # circular generated portrait
            "font-size: 20px",        # emoji fallback (Classic)
            "font-size: 21px",        # emoji fallback (Team Den)
            "font-size: 15px",        # initial fallback (Team Den)
            "font-size: 14px",        # initial fallback (Classic) + sender name
            "font-weight: 650",
            "line-height: 1.25",
            "gap: 10px",              # avatar-to-name spacing
            "margin-bottom: 10px",    # balanced .msg-role rhythm (Classic)
            "margin-bottom: 5px",     # balanced .msg-role rhythm (Team Den)
            "margin-right: 10px",     # header avatar-to-title spacing
            "object-fit: cover",
            "object-position: center 20%",  # face framing
            "@media (max-width: 640px)",
            "@media (max-width: 720px)",
            'html:not([data-layout="team-den"])',
            'html[data-layout="team-den"]',
        ):
            self.assertIn(needle, stripped, f"spec value missing from sheet: {needle}")

    def test_css_scopes_never_touch_sidebar_avatars(self) -> None:
        # wp-l4a.7 owns the sidebar avatar files; this sheet must not target them.
        stripped = _strip_css_comments(POLISH_CSS.read_text(encoding="utf-8"))
        for forbidden in (
            ".epfp-sidebar-avatar",
            ".td-avatar-monogram",
            ".td-avatar-wrap",
            ".session-item",
            ".council-avatar",
        ):
            self.assertNotIn(forbidden, stripped, f"sheet reaches into wp-l4a.7 scope: {forbidden}")

    def test_index_html_link_present_once_directly_after_alpha_self_pfp(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        self.assertEqual(html.count(POLISH_LINK), 1, "polish <link> missing or duplicated")
        lines = html.splitlines()
        try:
            anchor = lines.index(ALPHA_SELF_PFP_LINK.strip())
        except ValueError:
            anchor = next(i for i, ln in enumerate(lines) if ALPHA_SELF_PFP_LINK in ln)
        self.assertIn(
            POLISH_LINK,
            lines[anchor + 1],
            "polish <link> must sit directly after the alpha-self-pfp.css <link>",
        )
        # Base sheets the polish overrides must stay wired.
        self.assertIn('<link rel="stylesheet" href="/css/emoji-pfp-picker.css">', html)
        self.assertIn(ALPHA_SELF_PFP_LINK, html)

    def test_zero_dom_loss_chat_header_landmarks(self) -> None:
        html = INDEX_HTML.read_text(encoding="utf-8")
        for landmark in (
            'id="threadHeader"',
            'id="hdrTitle"',
            'id="threadInner"',
            'class="header-left"',
            "msg-role-left",
            "msg-sender-name",
            "msg-avatar",
            "WolfeDenEmojiPfp.syncHeaderAvatar",
            "WolfeDenEmojiPfp.renderUserAvatarHtml",
            "WolfeDenEmojiPfp.renderAgentAvatarHtml",
        ):
            self.assertIn(landmark, html, f"missing existing landmark {landmark}")


# ---------------------------------------------------------------------------
# Live E2E: faithful synthetic chat rows + header avatar injected into the
# real index.html on the hermetic server, then measured in ONE synchronous
# evaluate so no app timer (refreshAll / syncHeaderAvatar / observers) can
# mutate the DOM between injection and measurement.
# ---------------------------------------------------------------------------

INJECT_AND_MEASURE_JS = r"""(layoutOverride) => {
  if (layoutOverride) {
    document.documentElement.setAttribute('data-layout', layoutOverride);
  }
  const header = document.getElementById('threadHeader');
  const title = document.getElementById('hdrTitle');
  const inner = document.getElementById('threadInner');
  if (!header || !title || !inner) return { error: 'chat landmarks missing' };
  // The app reveals the header with display:flex (index.html renderThread).
  header.style.display = 'flex';
  title.textContent = 'Smoke Beta 1';
  const left = header.querySelector('.header-left');
  if (!left) return { error: '.header-left missing' };

  // Header avatar — mirrors emoji-pfp-picker.js syncHeaderAvatar() markup.
  let headerAvatar = left.querySelector('.epfp-header-avatar');
  if (!headerAvatar) {
    headerAvatar = document.createElement('button');
    headerAvatar.type = 'button';
    left.insertBefore(headerAvatar, title);
  }
  headerAvatar.className = 'epfp-avatar epfp-header-avatar is-editable is-emoji';
  headerAvatar.textContent = '\u{1F43A}';

  // Chat rows — mirror index.html renderMessage() markup for user / agent /
  // assistant senders (button vs span avatars, meta line, model badge).
  inner.querySelectorAll('[id^="l4a8-"]').forEach((n) => n.remove());
  const mk = (id, className, roleHtml, bodyHtml) => {
    const div = document.createElement('div');
    div.className = className;
    div.id = id;
    div.innerHTML = roleHtml + bodyHtml;
    inner.appendChild(div);
    return div;
  };
  mk('l4a8-user', 'msg-user',
    '<div class="msg-role"><span class="msg-role-left">' +
      '<button type="button" class="epfp-avatar is-emoji msg-avatar epfp-user-avatar is-editable"' +
        ' title="Change your emoji avatar" data-epfp-type="user" data-epfp-key="user"' +
        ' data-epfp-name="You" data-epfp-edit="1" aria-label="Change your emoji avatar">\u{1F98A}</button>' +
      '<span class="msg-sender-name">You</span></span>' +
      '<span class="msg-role-right"><span class="ts">10:23</span></span></div>',
    '<div class="md"><p>Ship it.</p></div>');
  mk('l4a8-agent', 'msg-agent kind-agent',
    '<div class="msg-role"><span class="msg-role-left">' +
      '<button type="button" class="epfp-avatar is-emoji msg-avatar msg-agent-avatar kind-agent is-editable"' +
        ' title="Change emoji avatar for Wolfe" data-epfp-name="Wolfe" data-epfp-edit="1"' +
        ' aria-label="Change emoji avatar for Wolfe">\u{1F43A}</button>' +
      '<span class="msg-sender-name">Wolfe</span>' +
      '<span class="msg-agent-meta">opus-5-5 · high</span></span>' +
      '<span class="msg-role-right"><span class="ts">10:24</span></span></div>',
    '<div class="md"><p>On it.</p></div>');
  mk('l4a8-assistant', 'msg-assistant',
    '<div class="msg-role"><span class="msg-role-left">' +
      '<span class="epfp-avatar is-initial msg-avatar fam-claude" aria-hidden="true">S</span>' +
      '<span class="msg-sender-name">Assistant</span>' +
      '<span class="epfp-sender-model" title="claude-opus-5-5">claude-opus-5-5</span></span>' +
      '<span class="msg-role-right"><span class="ts">10:25</span></span></div>',
    '<div class="md"><p>Done.</p></div>');
  // Portrait overlay row — mirrors alpha-self-pfp.js applyLiveAvatars() overlay.
  const png = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';
  mk('l4a8-portrait', 'msg-agent kind-agent',
    '<div class="msg-role"><span class="msg-role-left">' +
      '<span class="epfp-avatar is-initial msg-avatar msg-agent-avatar kind-agent has-aspfp-img"' +
        ' data-epfp-name="Neon"><img class="aspfp-img" alt="" aria-hidden="true"' +
        ' src="' + png + '"></span>' +
      '<span class="msg-sender-name">Neon</span></span>' +
      '<span class="msg-role-right"><span class="ts">10:26</span></span></div>',
    '<div class="md"><p>Portrait framing.</p></div>');
  // Grouped consecutive row — Team Den hides .msg-avatar and .msg-role.
  const grouped = mk('l4a8-grouped', 'msg-assistant',
    '<div class="msg-role"><span class="msg-role-left">' +
      '<span class="epfp-avatar is-initial msg-avatar fam-claude" aria-hidden="true">S</span>' +
      '<span class="msg-sender-name">Assistant</span></span></div>',
    '<div class="md"><p>Grouped follow-up.</p></div>');
  grouped.setAttribute('data-team-grouped', '1');
  grouped.setAttribute('data-gutter-ts', '10:27');

  // --- Measure (synchronous; nothing can mutate between here and above) ---
  const q = (sel) => document.querySelector(sel);
  const rect = (el) => {
    if (!el) return null;
    const r = el.getBoundingClientRect();
    return { w: r.width, h: r.height, left: r.left, right: r.right };
  };
  const css = (el) => (el ? getComputedStyle(el) : null);
  const num = (el, prop) => {
    const s = css(el);
    return s ? parseFloat(s[prop]) : null;
  };
  const str = (el, prop) => {
    const s = css(el);
    return s ? s[prop] : null;
  };
  const userAv = q('#l4a8-user .epfp-user-avatar');
  const agentAv = q('#l4a8-agent .msg-agent-avatar');
  const asstAv = q('#l4a8-assistant .msg-avatar');
  const portAv = q('#l4a8-portrait .has-aspfp-img');
  const portImg = q('#l4a8-portrait .aspfp-img');
  const roleLeft = q('#l4a8-agent .msg-role-left');
  const roleEl = q('#l4a8-agent .msg-role');
  const nameEl = q('#l4a8-agent .msg-sender-name');
  const grpAv = q('#l4a8-grouped .msg-avatar');
  const grpRole = q('#l4a8-grouped .msg-role');
  if (!userAv || !agentAv || !asstAv || !portAv || !portImg || !roleLeft || !roleEl || !nameEl || !grpAv || !grpRole) {
    return { error: 'injected nodes missing' };
  }
  const leftCs = css(roleLeft);
  const ru = rect(userAv);
  const ra = rect(agentAv);
  const rs = rect(asstAv);
  const rh = rect(headerAvatar);
  const rp = rect(portAv);
  const rn = rect(nameEl);
  return {
    userW: ru ? ru.w : null, userH: ru ? ru.h : null,
    agentW: ra ? ra.w : null, agentH: ra ? ra.h : null,
    assistantW: rs ? rs.w : null, assistantH: rs ? rs.h : null,
    headerW: rh ? rh.w : null, headerH: rh ? rh.h : null,
    portraitW: rp ? rp.w : null, portraitH: rp ? rp.h : null,
    avatarToNameGap: (rn && ra) ? (rn.left - ra.right) : null,
    portraitRadius: str(portAv, 'borderRadius'),
    chatRadius: str(agentAv, 'borderRadius'),
    headerRadius: str(headerAvatar, 'borderRadius'),
    imgFit: str(portImg, 'objectFit'),
    imgPos: str(portImg, 'objectPosition'),
    nameSize: num(nameEl, 'fontSize'),
    nameWeight: num(nameEl, 'fontWeight'),
    emojiSize: num(agentAv, 'fontSize'),
    initialSize: num(asstAv, 'fontSize'),
    headerEmojiSize: num(headerAvatar, 'fontSize'),
    roleLeftGap: parseFloat(leftCs.rowGap || leftCs.gap),
    roleLeftAlign: leftCs.alignItems,
    roleMarginBottom: num(roleEl, 'marginBottom'),
    headerMarginRight: num(headerAvatar, 'marginRight'),
    groupedAvatarDisplay: str(grpAv, 'display'),
    groupedRoleDisplay: str(grpRole, 'display'),
    docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    theme: document.documentElement.getAttribute('data-theme'),
    layout: document.documentElement.getAttribute('data-layout'),
  };
}"""


@unittest.skipUnless(PLAYWRIGHT_AVAILABLE, "playwright is not installed")
class TestChatHeaderPfpPlaywright(_HermeticE2EServerMixin, unittest.TestCase):
    """Rendered geometry across Desktop/iPad/iPhone in Dark & Light themes."""

    def _assert_geometry(self, geo: dict, vp_name: str, label: str) -> None:
        lo = 36.0 if vp_name != "iphone" else 34.0
        hi = 40.0
        for prefix in ("user", "agent", "assistant", "header"):
            w = geo[f"{prefix}W"]
            h = geo[f"{prefix}H"]
            self.assertIsNotNone(w, f"[{label}] {prefix} avatar not rendered")
            self.assertGreaterEqual(w, lo - 0.5, f"[{label}] {prefix} avatar width {w} < {lo}")
            self.assertLessEqual(w, hi + 0.5, f"[{label}] {prefix} avatar width {w} > {hi}")
            self.assertGreaterEqual(h, lo - 0.5, f"[{label}] {prefix} avatar height {h} < {lo}")
            self.assertLessEqual(h, hi + 0.5, f"[{label}] {prefix} avatar height {h} > {hi}")
            self.assertAlmostEqual(w, h, delta=0.5, msg=f"[{label}] {prefix} avatar not square")
        # Exact spec pins per viewport band.
        expected_header = 36.0 if vp_name == "iphone" else 38.0
        self.assertAlmostEqual(geo["headerW"], expected_header, delta=0.5,
                               msg=f"[{label}] header avatar should be {expected_header}px")
        for prefix in ("user", "agent", "assistant"):
            self.assertAlmostEqual(geo[f"{prefix}W"], 38.0, delta=0.5,
                                   msg=f"[{label}] {prefix} chat avatar should be 38px")
        self.assertAlmostEqual(geo["portraitW"], 38.0, delta=0.5,
                               msg=f"[{label}] portrait avatar should be 38px")
        # Typography & spacing.
        self.assertGreaterEqual(geo["nameSize"], 13.5, f"[{label}] sender name too small: {geo['nameSize']}")
        self.assertLessEqual(geo["nameSize"], 15.0, f"[{label}] sender name too big: {geo['nameSize']}")
        self.assertAlmostEqual(geo["nameWeight"], 650.0, delta=1.0,
                               msg=f"[{label}] sender name weight: {geo['nameWeight']}")
        self.assertGreaterEqual(geo["roleLeftGap"], 10.0, f"[{label}] avatar-to-name gap: {geo['roleLeftGap']}")
        self.assertEqual(geo["roleLeftAlign"], "center", f"[{label}] msg-role-left not vertically centered")
        self.assertAlmostEqual(geo["roleMarginBottom"], 10.0, delta=0.5,
                               msg=f"[{label}] msg-role margin-bottom: {geo['roleMarginBottom']}")
        self.assertAlmostEqual(geo["headerMarginRight"], 10.0, delta=0.5,
                               msg=f"[{label}] header avatar margin-right: {geo['headerMarginRight']}")
        self.assertAlmostEqual(geo["emojiSize"], 20.0, delta=0.5,
                               msg=f"[{label}] emoji avatar font-size: {geo['emojiSize']}")
        self.assertAlmostEqual(geo["initialSize"], 14.0, delta=0.5,
                               msg=f"[{label}] initial avatar font-size: {geo['initialSize']}")
        self.assertAlmostEqual(geo["headerEmojiSize"], 20.0, delta=0.5,
                               msg=f"[{label}] header emoji font-size: {geo['headerEmojiSize']}")
        # Shapes & framing.
        self.assertEqual(geo["chatRadius"], "10px", f"[{label}] chat fallback radius: {geo['chatRadius']}")
        self.assertEqual(geo["headerRadius"], "10px", f"[{label}] header fallback radius: {geo['headerRadius']}")
        self.assertEqual(geo["portraitRadius"], "999px", f"[{label}] portrait not circular: {geo['portraitRadius']}")
        self.assertEqual(geo["imgFit"], "cover", f"[{label}] portrait object-fit: {geo['imgFit']}")
        self.assertEqual(geo["imgPos"], "50% 20%", f"[{label}] portrait object-position: {geo['imgPos']}")
        # Overflow.
        self.assertLessEqual(geo["docOverflow"], 1, f"[{label}] horizontal overflow: {geo['docOverflow']}px")

    def _assert_team_den_geometry(self, geo: dict, vp_name: str, label: str) -> None:
        expected_av = 36.0 if vp_name == "iphone" else 40.0
        expected_gap_min = 10.0 if vp_name == "iphone" else 12.0
        for prefix in ("user", "agent", "assistant", "portrait"):
            w = geo[f"{prefix}W"]
            h = geo[f"{prefix}H"]
            self.assertIsNotNone(w, f"[{label}] {prefix} avatar not rendered")
            self.assertAlmostEqual(w, expected_av, delta=0.5,
                                   msg=f"[{label}] {prefix} avatar width should be {expected_av}px, got {w}")
            self.assertAlmostEqual(h, expected_av, delta=0.5,
                                   msg=f"[{label}] {prefix} avatar height should be {expected_av}px, got {h}")
        expected_header = 36.0 if vp_name == "iphone" else 38.0
        self.assertAlmostEqual(geo["headerW"], expected_header, delta=0.5,
                               msg=f"[{label}] header avatar should be {expected_header}px")
        self.assertIsNotNone(geo["avatarToNameGap"], f"[{label}] avatarToNameGap missing")
        self.assertGreaterEqual(geo["avatarToNameGap"], expected_gap_min - 0.5,
                                f"[{label}] avatar-to-name gap {geo['avatarToNameGap']} < {expected_gap_min}")
        # Typography & spacing.
        self.assertAlmostEqual(geo["nameSize"], 14.0, delta=0.5,
                               msg=f"[{label}] sender name should be 14px, got {geo['nameSize']}")
        self.assertAlmostEqual(geo["nameWeight"], 650.0, delta=1.0,
                               msg=f"[{label}] sender name weight: {geo['nameWeight']}")
        self.assertGreaterEqual(geo["roleLeftGap"], 10.0, f"[{label}] role-left gap: {geo['roleLeftGap']}")
        self.assertEqual(geo["roleLeftAlign"], "center", f"[{label}] msg-role-left not vertically centered")
        self.assertAlmostEqual(geo["roleMarginBottom"], 5.0, delta=0.5,
                               msg=f"[{label}] msg-role margin-bottom: {geo['roleMarginBottom']}")
        self.assertAlmostEqual(geo["emojiSize"], 21.0, delta=0.5,
                               msg=f"[{label}] emoji avatar font-size: {geo['emojiSize']}")
        self.assertAlmostEqual(geo["initialSize"], 15.0, delta=0.5,
                               msg=f"[{label}] initial avatar font-size: {geo['initialSize']}")
        # Shapes & framing.
        self.assertEqual(geo["chatRadius"], "12px", f"[{label}] Team Den fallback radius: {geo['chatRadius']}")
        self.assertEqual(geo["portraitRadius"], "999px", f"[{label}] portrait not circular: {geo['portraitRadius']}")
        self.assertEqual(geo["imgFit"], "cover", f"[{label}] portrait object-fit: {geo['imgFit']}")
        self.assertEqual(geo["imgPos"], "50% 20%", f"[{label}] portrait object-position: {geo['imgPos']}")
        # Slack-style consecutive grouping preserved.
        self.assertEqual(geo["groupedAvatarDisplay"], "none", f"[{label}] grouped .msg-avatar must stay hidden")
        self.assertEqual(geo["groupedRoleDisplay"], "none", f"[{label}] grouped .msg-role must stay hidden")
        # Overflow.
        self.assertLessEqual(geo["docOverflow"], 1, f"[{label}] horizontal overflow: {geo['docOverflow']}px")

    def test_avatar_geometry_spacing_overflow_dark_and_light(self) -> None:
        results: dict[str, dict] = {}
        with sync_playwright() as pw:
            browser = launch_chromium_hermetic(pw, headless=True)
            try:
                for layout in ("classic", "team-den"):
                    for theme in ("dark", "light"):
                        for vp_name, width, height in VIEWPORTS:
                            label = f"{layout}/{theme}/{vp_name}"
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
                                geo = page.evaluate(INJECT_AND_MEASURE_JS, layout)
                            finally:
                                context.close()
                            self.assertEqual(page_errors, [], f"[{label}] pageerrors: {page_errors}")
                            self.assertIsInstance(geo, dict, f"[{label}] no measurement returned")
                            self.assertIsNone(geo.get("error"), f"[{label}] injection failed: {geo.get('error')}")
                            self.assertEqual(geo.get("theme"), theme, f"[{label}] wrong theme applied")
                            self.assertEqual(geo.get("layout"), layout, f"[{label}] expected {layout} layout")
                            results[label] = geo
                            if layout == "team-den":
                                self._assert_team_den_geometry(geo, vp_name, label)
                            else:
                                self._assert_geometry(geo, vp_name, label)
            finally:
                browser.close()

        # Dark & Warm Parchment Light parity: identical geometry per viewport & layout.
        for layout in ("classic", "team-den"):
            for vp_name, _w, _h in VIEWPORTS:
                dark = results[f"{layout}/dark/{vp_name}"]
                light = results[f"{layout}/light/{vp_name}"]
                for key in PARITY_KEYS:
                    self.assertAlmostEqual(
                        dark[key], light[key], delta=0.5,
                        msg=f"[{layout}/{vp_name}] theme parity broken on {key}: "
                            f"dark={dark[key]} light={light[key]}",
                    )


if __name__ == "__main__":
    unittest.main()