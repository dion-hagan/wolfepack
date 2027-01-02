"""Verification tests for wp-643.50 Part 1: WolfeDen & Desktop Option B logo."""

from __future__ import annotations

import pathlib
import re
import struct
import unittest
import xml.etree.ElementTree as ET

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
ASSETS_DIR = WOLFEDEN_DIR / "assets"
CSS_DIR = WOLFEDEN_DIR / "css"
JS_DIR = WOLFEDEN_DIR / "js"
DESKTOP_DIR = ROOT / "packages" / "desktop"
DESKTOP_BUILD_DIR = DESKTOP_DIR / "build"

SVG_PATH = ASSETS_DIR / "wolf-favicon.svg"
ICON_192 = ASSETS_DIR / "wolf-icon-192.png"
ICON_512 = ASSETS_DIR / "wolf-icon-512.png"
WOLF_ICO = ASSETS_DIR / "wolf-icon.ico"
DESKTOP_PNG = DESKTOP_BUILD_DIR / "icon.png"
DESKTOP_ICO = DESKTOP_BUILD_DIR / "icon.ico"
GENERATE_ICONS_PY = DESKTOP_DIR / "scripts" / "generate_icons.py"

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
OPTION_B_COLORS = ("#34d399", "#10a372", "#061b14", "#0d3829", "#ffffff")


def _parse_ico_frames(path: pathlib.Path) -> list[int]:
    """Validate PNG-in-ICO structure and return square frame dimensions."""
    data = path.read_bytes()
    assert len(data) >= 6, f"ICO too short: {path}"
    reserved, ico_type, count = struct.unpack("<HHH", data[:6])
    assert (reserved, ico_type) == (0, 1), f"Invalid ICO header: {path}"
    assert count >= 1, f"Empty ICO: {path}"
    sizes: list[int] = []
    for idx in range(count):
        off = 6 + idx * 16
        w, h, _colors, _res, _planes, _bpp, size_bytes, data_off = struct.unpack(
            "<BBBBHHII", data[off : off + 16]
        )
        dim_w = 256 if w == 0 else w
        dim_h = 256 if h == 0 else h
        assert dim_w == dim_h, f"Non-square ICO frame {idx} in {path}: {dim_w}x{dim_h}"
        payload = data[data_off : data_off + size_bytes]
        assert len(payload) == size_bytes, f"Truncated ICO frame {idx} in {path}"
        assert payload.startswith(PNG_SIGNATURE), f"ICO frame {idx} in {path} is not PNG"
        pw, ph, bit_depth, color_type = struct.unpack(">IIBB", payload[16:26])
        assert (pw, ph) == (dim_w, dim_h), f"ICO frame {idx} IHDR mismatch in {path}"
        assert (bit_depth, color_type) == (8, 6), f"ICO frame {idx} not 8-bit RGBA in {path}"
        sizes.append(dim_w)
    return sizes


class TestWp64350WolfedenLogo(unittest.TestCase):
    def test_canonical_option_b_svg(self) -> None:
        self.assertTrue(SVG_PATH.is_file(), f"Missing {SVG_PATH}")
        raw = SVG_PATH.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM forbidden")
        self.assertNotIn(b"\r\n", raw, "CRLF forbidden (use LF)")
        text = raw.decode("utf-8")

        elem = ET.fromstring(text)
        self.assertTrue(elem.tag.endswith("svg"), f"Unexpected root tag: {elem.tag}")
        self.assertEqual(elem.attrib.get("viewBox"), "0 0 64 64")
        self.assertIn('xmlns="http://www.w3.org/2000/svg"', text)
        lowered = text.lower()
        for color in OPTION_B_COLORS:
            self.assertIn(color, lowered, f"Missing canonical Option B color {color}")
        # Confirm legacy pixel-art amber wolf colors are gone.
        self.assertNotIn("#f4ad54", lowered)
        self.assertNotIn("#1c1815", lowered)

    def test_generated_pngs_have_valid_rgba_headers_and_exact_dimensions(self) -> None:
        specs = (
            (ICON_192, (192, 192)),
            (ICON_512, (512, 512)),
            (DESKTOP_PNG, (256, 256)),
        )
        for path, expected_dims in specs:
            self.assertTrue(path.is_file(), f"Missing PNG: {path}")
            data = path.read_bytes()
            self.assertTrue(data.startswith(PNG_SIGNATURE), f"Invalid PNG signature: {path}")
            ihdr_len = struct.unpack(">I", data[8:12])[0]
            self.assertEqual(ihdr_len, 13, f"Invalid IHDR length: {path}")
            self.assertEqual(data[12:16], b"IHDR", f"Missing IHDR chunk: {path}")
            width, height, bit_depth, color_type = struct.unpack(">IIBB", data[16:26])
            self.assertEqual((width, height), expected_dims, f"Dimension mismatch for {path}")
            self.assertEqual((bit_depth, color_type), (8, 6), f"Expected 8-bit RGBA for {path}")

    def test_generated_icos_have_expected_multisize_frames(self) -> None:
        self.assertEqual(sorted(_parse_ico_frames(WOLF_ICO)), [16, 32, 48])
        self.assertEqual(sorted(_parse_ico_frames(DESKTOP_ICO)), [16, 32, 48, 256])

    def test_generate_icons_script_matches_option_b_palette(self) -> None:
        raw = GENERATE_ICONS_PY.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM forbidden")
        self.assertNotIn(b"\r\n", raw, "CRLF forbidden (use LF)")
        src = raw.decode("utf-8").lower()
        for color in OPTION_B_COLORS:
            self.assertIn(color, src, f"generate_icons.py missing Option B color {color}")
        self.assertNotIn("#f59e0b", src)
        self.assertNotIn("#fbbf24", src)

    def test_wolfeden_brand_marks_render_option_b_svg(self) -> None:
        index_html = (WOLFEDEN_DIR / "index.html").read_text(encoding="utf-8")
        self.assertIn(
            '<div class="brand"><img class="brand-logo-mark" src="/assets/wolf-favicon.svg" alt="" width="22" height="22" aria-hidden="true"><span class="hearth-dot"></span><span>WolfeDen</span></div>',
            index_html,
        )

        sidebar_css = (CSS_DIR / "sidebar-impeccable-polish.css").read_text(encoding="utf-8")
        self.assertIn("#appSidebar .brand .brand-logo-mark", sidebar_css)
        self.assertIn("#appSidebar .brand .hearth-dot", sidebar_css)
        self.assertIn("display: none;", sidebar_css)
        # Strict token policy: zero literal hex colors in sidebar-impeccable-polish.css.
        self.assertNotRegex(sidebar_css, r"#[0-9a-fA-F]{3,8}\b")

        mobile_html = (WOLFEDEN_DIR / "mobile.html").read_text(encoding="utf-8")
        self.assertIn('class="mc-brand-logo" src="/assets/wolf-favicon.svg"', mobile_html)
        self.assertNotIn('<span class="mc-brand-mark" aria-hidden="true">W</span>', mobile_html)
        mobile_css = (CSS_DIR / "mobile-companion-shell.css").read_text(encoding="utf-8")
        self.assertIn(".mc-brand-logo", mobile_css)

        onboarding_js = (JS_DIR / "onboarding-wizard.js").read_text(encoding="utf-8")
        self.assertIn('className: "ob-brand-logo", src: "/assets/wolf-favicon.svg"', onboarding_js)
        self.assertNotRegex(
            onboarding_js,
            r'el\("span",\s*\{\s*className:\s*"ob-brand-mark"[^}]*\},\s*"W"\)',
        )
        onboarding_css = (CSS_DIR / "onboarding-wizard.css").read_text(encoding="utf-8")
        self.assertIn(".ob-brand-logo", onboarding_css)

        about_html = (WOLFEDEN_DIR / "about.html").read_text(encoding="utf-8")
        self.assertIn('class="brand-logo-mark" src="/assets/wolf-favicon.svg"', about_html)
        self.assertIn('href="/about"', about_html)

        guide_html = (WOLFEDEN_DIR / "guide.html").read_text(encoding="utf-8")
        self.assertEqual(
            guide_html.count('class="brand-logo-mark" src="/assets/wolf-favicon.svg"'),
            2,
            "Expected Option B brand logo mark in both mobile bar and sidebar of guide.html",
        )

    def test_server_allows_ico_asset_mime_type(self) -> None:
        server_src = (WOLFEDEN_DIR / "server.py").read_text(encoding="utf-8")
        m = re.search(r"ASSET_CONTENT_TYPES\s*=\s*\{(.*?)\}", server_src, flags=re.S)
        self.assertIsNotNone(m, "ASSET_CONTENT_TYPES missing from server.py")
        assert m is not None
        self.assertIn('".ico": "image/x-icon"', m.group(1))
        routes_static = (WOLFEDEN_DIR / "routes_static.py").read_text(encoding="utf-8")
        self.assertIn('if path == "/favicon.ico":', routes_static)
        self.assertIn('serve_asset(handler, "wolf-favicon.svg", srv)', routes_static)


if __name__ == "__main__":
    unittest.main()
