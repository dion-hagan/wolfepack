"""Regression tests for WolfeDen mobile web UI layout & responsiveness."""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
GUIDE_HTML = WOLFEDEN_DIR / "guide.html"
CHANNELS_CSS = WOLFEDEN_DIR / "css" / "team-den-channels.css"
NEW_MENU_JS = WOLFEDEN_DIR / "js" / "team-den-new-menu.js"


def _extract_media_blocks(css: str, query_fragment: str) -> str:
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


class TestWolfedenMobileUI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.index_bytes = INDEX_HTML.read_bytes()
        cls.guide_bytes = GUIDE_HTML.read_bytes()
        cls.index_text = cls.index_bytes.decode("utf-8")
        cls.guide_text = cls.guide_bytes.decode("utf-8")
        # wp-m2a.6 Monolith-Freeze extraction: the mobile drawer/footer rules live
        # in css/team-den-channels.css and the + New menu wiring in
        # js/team-den-new-menu.js; both are linked/loaded from index.html.
        cls.channels_css = CHANNELS_CSS.read_text(encoding="utf-8")
        cls.new_menu_js = NEW_MENU_JS.read_text(encoding="utf-8")
        m_idx = re.search(r"<style[^>]*>(.*?)</style>", cls.index_text, re.S)
        assert m_idx is not None, "index.html missing <style> block"
        cls.index_css = m_idx.group(1)
        m_guide = re.search(r"<style[^>]*>(.*?)</style>", cls.guide_text, re.S)
        assert m_guide is not None, "guide.html missing <style> block"
        cls.guide_css = m_guide.group(1)

    def test_file_hygiene_utf8_no_bom_and_lf(self) -> None:
        for path, raw in [(INDEX_HTML, self.index_bytes), (GUIDE_HTML, self.guide_bytes)]:
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{path.name} must not have a UTF-8 BOM")
            self.assertNotIn(b"\r\n", raw, f"{path.name} must use LF line endings")

    def test_viewport_meta_supports_safe_area_insets(self) -> None:
        for name, text in [("index.html", self.index_text), ("guide.html", self.guide_text)]:
            m = re.search(r'<meta\s+name="viewport"\s+content="([^"]+)"', text)
            self.assertIsNotNone(m, f"{name} missing viewport meta tag")
            self.assertIn("viewport-fit=cover", m.group(1), f"{name} viewport must include viewport-fit=cover")

    def test_mobile_sidebar_drawer_backdrop_and_footer(self) -> None:
        self.assertIn('id="sidebarBackdrop"', self.index_text)
        self.assertIn('id="mobileSidebarFooter"', self.index_text)
        self.assertIn('id="newMenuCouncilBtn"', self.index_text)
        footer_idx = self.index_text.index('id="mobileSidebarFooter"')
        footer_slice = self.index_text[footer_idx : footer_idx + 500]
        self.assertIn('href="/guide"', footer_slice)
        self.assertNotIn('id="mobileOpenCouncilBtn"', footer_slice)

        css_820 = _extract_media_blocks(self.index_css + "\n" + self.channels_css, "max-width: 820px")
        self.assertIn("min(88vw, 360px)", css_820)
        self.assertIn("overscroll-behavior: contain", css_820)
        self.assertIn(".sidebar-backdrop", css_820)
        self.assertIn(".mobile-sidebar-footer", css_820)
        self.assertIn(".session-row-2", css_820)
        self.assertIn("flex-wrap: wrap", css_820)

        self.assertIn("sidebarBackdrop", self.index_text)
        self.assertRegex(self.index_text, r"sidebarBackdrop[\s\S]{0,180}setSidebarCollapsed\(true\)")
        self.assertRegex(self.new_menu_js, r"newMenuCouncilBtn[\s\S]{0,240}openCouncilModal\(\)")

    def test_mobile_thread_header_stacks_without_clipping(self) -> None:
        css_820 = _extract_media_blocks(self.index_css, "max-width: 820px")
        self.assertIn(".app.sidebar-collapsed .header", css_820)
        self.assertIn("flex-direction: column", css_820)
        self.assertIn("padding-left: 44px", css_820)
        self.assertIn(".header-actions", css_820)
        self.assertIn(".header-meta-right", css_820)
        self.assertIn("white-space: nowrap", css_820)

    def test_non_thread_views_clear_expand_sidebar_button(self) -> None:
        self.assertIn(".app.sidebar-collapsed .projects-head", self.index_css)
        css_820 = _extract_media_blocks(self.index_css, "max-width: 820px")
        for cls_name in (".projects-view", ".tasks-view", ".usage-view", ".settings-view"):
            self.assertIn(cls_name, css_820)
        self.assertIn("calc(56px + env(safe-area-inset-top, 0px))", css_820)
        self.assertIn(".app.sidebar-collapsed .projects-head", css_820)
        self.assertIn("padding-left: 0", css_820)

        css_900 = _extract_media_blocks(self.index_css, "max-width: 900px")
        self.assertIn(".settings-nav", css_900)
        self.assertIn("flex-wrap: nowrap", css_900)
        self.assertIn("overflow-x: auto", css_900)

    def test_chat_stream_prevents_horizontal_overflow(self) -> None:
        self.assertIn("overflow-wrap: anywhere", self.index_css)
        self.assertRegex(self.index_css, r"\.md\s+table[\s\S]{0,120}overflow-x:\s*auto")
        self.assertRegex(self.index_css, r"\.md\s+pre[\s\S]{0,140}overflow-x:\s*auto")

    def test_mobile_collapsible_composer_and_safe_area(self) -> None:
        for dom_id in (
            'id="composerMobileBar"',
            'id="composerOptsToggle"',
            'id="composerOptsSummary"',
            'id="composerMobileImgBtn"',
            'id="composerControls"',
        ):
            self.assertIn(dom_id, self.index_text)

        css_820 = _extract_media_blocks(self.index_css, "max-width: 820px")
        self.assertIn("env(safe-area-inset-bottom", css_820)

        css_640 = _extract_media_blocks(self.index_css, "max-width: 640px")
        self.assertIn(".composer-mobile-bar", css_640)
        self.assertIn(".composer-controls { display: none; }", css_640)
        self.assertIn(".composer-wrap.controls-open .composer-controls", css_640)

        self.assertIn("function updateComposerOptsSummary()", self.index_text)
        self.assertRegex(self.index_text, r"composerOptsToggle[\s\S]{0,260}controls-open")
        self.assertRegex(self.index_text, r"composerMobileImgBtn[\s\S]{0,260}attachImgInput\.click\(\)")
        # #attachImgInput must stay outside #composerControls so hidden mobile controls never block iOS file picking
        input_pos = self.index_text.index('id="attachImgInput"')
        controls_pos = self.index_text.index('id="composerControls"')
        self.assertLess(input_pos, controls_pos, "#attachImgInput must sit outside hidden #composerControls")

    def test_desktop_reading_column_caps_preserved(self) -> None:
        # Base desktop caps must remain intact and never be overridden by an unconditional max-width: 100% rule
        self.assertRegex(self.index_css, r"\.thread-inner\s*\{[^}]*max-width:\s*820px")
        self.assertRegex(self.index_css, r"\.msg-user\s*\{[^}]*max-width:\s*78%")
        unconditional_css = re.sub(r"@media[^{]+\{(?:[^{}]|\{[^{}]*\})*\}", "", self.index_css)
        for m in re.finditer(r"([^{}]+)\{([^{}]+)\}", unconditional_css):
            selectors = [s.strip() for s in m.group(1).split(",")]
            body = m.group(2)
            if "max-width: 100%" in body:
                self.assertNotIn(".thread-inner", selectors, "Unconditional rule must not override .thread-inner max-width")
                self.assertNotIn(".msg-user", selectors, "Unconditional rule must not override .msg-user max-width")

    def test_mobile_kanban_stacks_vertically_and_search_is_full_width(self) -> None:
        css_820 = _extract_media_blocks(self.index_css, "max-width: 820px")
        self.assertIn("#taskSearchInput", css_820)
        self.assertIn("width: 100% !important", css_820)
        self.assertRegex(css_820, r"\.kanban-board\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)")

    def test_modals_and_hermes_grids_prevent_overflow(self) -> None:
        self.assertRegex(self.index_css, r"\.field\s*\{[^}]*min-width:\s*0")
        self.assertIn("#newTierGroup", self.index_css)
        self.assertIn("repeat(3, minmax(0, 1fr))", self.index_css)
        self.assertIn('class="undo-modal-grid"', self.index_text)
        self.assertNotIn('grid-template-columns:260px 1fr', self.index_text)
        self.assertIn("minmax(min(300px, 100%), 1fr)", self.index_css)
        self.assertIn("minmax(min(280px, 100%), 1fr)", self.index_css)

        css_760 = _extract_media_blocks(self.index_css, "max-width: 760px")
        self.assertIn(".undo-modal-grid", css_760)

        css_640 = _extract_media_blocks(self.index_css, "max-width: 640px")
        self.assertIn("align-items: flex-end", css_640)
        self.assertIn("max-width: 100vw !important", css_640)
        self.assertIn("max-height: 92dvh", css_640)
        self.assertIn("env(safe-area-inset-bottom", css_640)

    def test_mobile_inputs_prevent_ios_zoom_and_keep_touch_targets(self) -> None:
        css_640 = _extract_media_blocks(self.index_css, "max-width: 640px")
        self.assertIn("font-size: 16px !important", css_640)
        self.assertIn("min-height: 36px", css_640)

    def test_guide_mobile_bar_and_overflow_guard(self) -> None:
        self.assertIn('class="hide-xs"', self.guide_text)
        self.assertIn("overflow-x: clip", self.guide_css)
        css_960 = _extract_media_blocks(self.guide_css, "max-width: 960px")
        self.assertIn("env(safe-area-inset-top", css_960)
        self.assertIn("env(safe-area-inset-bottom", css_960)
        css_520 = _extract_media_blocks(self.guide_css, "max-width: 520px")
        self.assertIn(".hide-xs", css_520)

    def test_inline_scripts_parse_cleanly_with_node(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        with tempfile.TemporaryDirectory() as tmp:
            for path, text in [(INDEX_HTML, self.index_text), (GUIDE_HTML, self.guide_text)]:
                scripts = re.findall(r"<script[^>]*>(.*?)</script>", text, re.S)
                self.assertTrue(scripts, f"{path.name} expected at least one <script> block")
                out = pathlib.Path(tmp) / f"{path.stem}.js"
                out.write_text("\n;\n".join(scripts), encoding="utf-8")
                res = subprocess.run([node, "--check", str(out)], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"{path.name} JS syntax error:\n{res.stderr}")


if __name__ == "__main__":
    unittest.main()
