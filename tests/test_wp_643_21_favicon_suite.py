"""Hermetic verification tests for the WolfePack brand favicon suite (`wp-643.21`)."""

from __future__ import annotations

import gc
import importlib.util
import pathlib
import struct
import sys
import tempfile
import threading
import unittest
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
STATIC_DIR = SITE_DIR / "static"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
CONCEPTS_DIR = SITE_DIR / "concepts"


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wolfepack_site_build_favicon", SITE_DIR / "build.py")
site_server = _load_module("wolfepack_site_server_favicon", SITE_DIR / "server.py")

EXPECTED_HEAD_LINKS = (
    '<link rel="icon" type="image/svg+xml" href="/favicon.svg?v=2">',
    '<link rel="icon" href="/favicon.ico?v=2" sizes="any">',
    '<link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">',
)

ICON_SPECS = (
    ("favicon.svg", "image/svg+xml; charset=utf-8"),
    ("favicon.ico", "image/x-icon"),
    ("apple-touch-icon.png", "image/png"),
)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class TestFaviconSuite(unittest.TestCase):
    def test_favicon_svg_valid_xml_and_brand_palette(self) -> None:
        svg_path = STATIC_DIR / "favicon.svg"
        self.assertTrue(svg_path.is_file(), f"Missing {svg_path}")
        raw = svg_path.read_text(encoding="utf-8")
        self.assertLess(len(raw.encode("utf-8")), 4096)

        root = ET.fromstring(raw)
        self.assertTrue(root.tag.endswith("svg"))
        self.assertEqual(root.attrib.get("viewBox"), "0 0 64 64")
        lowered = raw.lower()
        for hex_color in ("#34d399", "#10a372", "#061b14", "#0d3829", "#ffffff"):
            self.assertIn(hex_color, lowered)

    def test_apple_touch_icon_png_valid_180x180(self) -> None:
        png_path = STATIC_DIR / "apple-touch-icon.png"
        self.assertTrue(png_path.is_file(), f"Missing {png_path}")
        data = png_path.read_bytes()
        self.assertTrue(data.startswith(PNG_SIGNATURE))
        self.assertEqual(data[12:16], b"IHDR")
        width, height = struct.unpack(">II", data[16:24])
        self.assertEqual((width, height), (180, 180))

    def test_favicon_ico_valid_multiframe_16_and_32(self) -> None:
        ico_path = STATIC_DIR / "favicon.ico"
        self.assertTrue(ico_path.is_file(), f"Missing {ico_path}")
        data = ico_path.read_bytes()
        self.assertGreaterEqual(len(data), 6 + 16 * 2)
        reserved, icon_type, count = struct.unpack("<HHH", data[:6])
        self.assertEqual((reserved, icon_type, count), (0, 1, 2))

        dims: set[tuple[int, int]] = set()
        for idx in range(count):
            entry_offset = 6 + idx * 16
            w, h, _colors, _res, _planes, _bpp, size, offset = struct.unpack(
                "<BBBBHHII", data[entry_offset : entry_offset + 16]
            )
            dims.add((w or 256, h or 256))
            self.assertGreater(size, 0)
            self.assertLessEqual(offset + size, len(data))

        self.assertEqual(dims, {(16, 16), (32, 32)})

    def test_build_site_outputs_root_icons_and_head_links_and_server_serves_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            out_dir = tmp_path / "dist"
            db_path = tmp_path / "waitlist.sqlite3"

            site_build.build_site(
                wiki_dir=WIKI_DIR,
                static_dir=STATIC_DIR,
                concepts_dir=CONCEPTS_DIR,
                out_dir=out_dir,
            )

            for icon_name, _mime in ICON_SPECS:
                dist_icon = out_dir / icon_name
                self.assertTrue(dist_icon.is_file(), f"Expected {dist_icon} at dist root")
                self.assertEqual(
                    dist_icon.read_bytes(),
                    (STATIC_DIR / icon_name).read_bytes(),
                    f"Root icon {icon_name} does not match static source",
                )

            pages = {
                "/": out_dir / "index.html",
                "/blog": out_dir / "blog" / "index.html",
                "/docs": out_dir / "docs" / "index.html",
                "/founder": out_dir / "founder" / "index.html",
                "/manifesto": out_dir / "manifesto" / "index.html",
                "/404": out_dir / "404.html",
            }
            for route, page_path in pages.items():
                self.assertTrue(page_path.is_file(), f"Missing built page {page_path} for {route}")
                html_text = page_path.read_text(encoding="utf-8")
                head_end = html_text.lower().find("</head>")
                self.assertGreater(head_end, 0, f"No </head> found in {route}")
                head_html = html_text[:head_end]
                for tag in EXPECTED_HEAD_LINKS:
                    self.assertIn(tag, head_html, f"Missing {tag} in <head> of {route}")

            server = site_server.create_server(
                dist_dir=out_dir,
                db_path=db_path,
                host="127.0.0.1",
                port=0,
            )
            host, port = server.server_address[:2]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://{host}:{port}"
                for icon_name, expected_mime in ICON_SPECS:
                    expected_bytes = (STATIC_DIR / icon_name).read_bytes()
                    for suffix in ("", "?v=2"):
                        url = f"{base}/{icon_name}{suffix}"

                        req_get = urllib.request.Request(url, method="GET")
                        with urllib.request.urlopen(req_get, timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertEqual(resp.headers.get("Content-Type"), expected_mime)
                            self.assertEqual(
                                resp.headers.get("Cache-Control"), "public, max-age=86400"
                            )
                            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                            self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
                            self.assertEqual(resp.read(), expected_bytes)

                        req_head = urllib.request.Request(url, method="HEAD")
                        with urllib.request.urlopen(req_head, timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertEqual(resp.headers.get("Content-Type"), expected_mime)
                            self.assertEqual(
                                resp.headers.get("Cache-Control"), "public, max-age=86400"
                            )
                            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                            self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
                            self.assertEqual(resp.read(), b"")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                del server
                gc.collect()


if __name__ == "__main__":
    unittest.main()
