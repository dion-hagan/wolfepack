"""Hermetic regression tests for wp-643.50 (Option B site logo) and wp-643.52 ('AI Is Here.')."""

from __future__ import annotations

import gc
import html
import importlib.util
import os
import pathlib
import re
import struct
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
STATIC_DIR = SITE_DIR / "static"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
CONCEPTS_DIR = SITE_DIR / "concepts"
CONTENT_DIR = SITE_DIR / "content"

OPTION_B_COLORS = ("#34d399", "#10a372", "#061b14", "#0d3829", "#ffffff")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wolfepack_site_build_wp64350", SITE_DIR / "build.py")
site_server = _load_module("wolfepack_site_server_wp64350", SITE_DIR / "server.py")


@pytest.fixture(scope="module")
def built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wp64350_dist")
    site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=STATIC_DIR,
        concepts_dir=CONCEPTS_DIR,
        content_dir=CONTENT_DIR,
        out_dir=out_dir,
    )
    return out_dir


def test_option_b_icon_assets_match_palette_and_dimensions() -> None:
    svg_path = STATIC_DIR / "favicon.svg"
    raw_svg = svg_path.read_text(encoding="utf-8")
    assert len(raw_svg.encode("utf-8")) < 4096
    root = ET.fromstring(raw_svg)
    assert root.tag.endswith("svg")
    assert root.attrib.get("viewBox") == "0 0 64 64"
    lowered = raw_svg.lower()
    for color in OPTION_B_COLORS:
        assert color in lowered, f"Missing Option B color {color} in favicon.svg"

    # 180x180 RGBA PNG
    png_bytes = (STATIC_DIR / "apple-touch-icon.png").read_bytes()
    assert png_bytes.startswith(PNG_SIGNATURE)
    assert png_bytes[12:16] == b"IHDR"
    w, h, _bit_depth, color_type = struct.unpack(">IIBB", png_bytes[16:26])
    assert (w, h) == (180, 180)
    assert color_type == 6, f"Expected RGBA PNG (color_type=6), got {color_type}"

    # Multi-frame ICO containing 16x16 and 32x32 PNGs
    ico_bytes = (STATIC_DIR / "favicon.ico").read_bytes()
    reserved, icon_type, count = struct.unpack("<HHH", ico_bytes[:6])
    assert (reserved, icon_type, count) == (0, 1, 2)
    dims: set[tuple[int, int]] = set()
    for idx in range(count):
        base = 6 + idx * 16
        iw, ih, _c, _r, _p, _bpp, size, offset = struct.unpack("<BBBBHHII", ico_bytes[base : base + 16])
        dims.add((iw or 256, ih or 256))
        assert ico_bytes[offset : offset + 8] == PNG_SIGNATURE
        assert size > 0
        assert offset + size <= len(ico_bytes)
    assert dims == {(16, 16), (32, 32)}


def test_brand_lockups_use_option_b_img_and_zero_duplicate_svg_ids(built_dist: pathlib.Path) -> None:
    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")
    manifesto_html = (built_dist / "manifesto" / "index.html").read_text(encoding="utf-8")

    # Navbar brand mark renders Option B img, not literal 'W'
    nav_mark_m = re.search(r'<span class="brand-mark" aria-hidden="true">(.*?)</span>', landing_html, re.S)
    assert nav_mark_m is not None, "Missing .brand-mark in navbar"
    assert '<img class="brand-mark-img" src="/favicon.svg"' in nav_mark_m.group(1)
    assert nav_mark_m.group(1).strip() != "W"

    # Manifesto brand mark renders Option B img, not literal 'W'
    man_mark_m = re.search(
        r'<span class="manifesto-brand-mark" aria-hidden="true">(.*?)</span>', manifesto_html, re.S
    )
    assert man_mark_m is not None, "Missing .manifesto-brand-mark on /manifesto"
    assert '<img class="brand-mark-img" src="/favicon.svg"' in man_mark_m.group(1)
    assert man_mark_m.group(1).strip() != "W"

    # Zero duplicate IDs inside inline <svg> elements on /
    seen_svg_ids: set[str] = set()
    dup_svg_ids: set[str] = set()
    for svg_block in re.findall(r"<svg\b[^>]*>.*?</svg>", landing_html, re.S):
        for svg_id in re.findall(r'\bid="([^"]+)"', svg_block):
            if svg_id in seen_svg_ids:
                dup_svg_ids.add(svg_id)
            seen_svg_ids.add(svg_id)
    assert not dup_svg_ids, f"Duplicate SVG IDs found on /: {sorted(dup_svg_ids)}"


def test_hero_ai_is_here_and_climate_change_deck_with_terms(built_dist: pathlib.Path) -> None:
    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")

    assert re.search(
        r'<h1>AI Is Here\. <em>Own the <button[^>]*class="term"[^>]*data-term="Runtime"[^>]*>Runtime</button>\.</em> Build on Your Own Iron\.</h1>',
        landing_html,
    )
    assert "ai is power" not in landing_html.lower()

    deck_m = re.search(r'<p\b[^>]*class="ed-hero-deck"[^>]*>(.*?)</p>', landing_html, re.S)
    assert deck_m is not None, "Missing .ed-hero-deck paragraph on /"
    deck_html = deck_m.group(1)
    deck_text = html.unescape(re.sub(r"<[^>]+>", "", deck_html))
    assert "Like climate change, AI isn’t something any of us can simply wish away" in deck_text
    assert "it’s a shared reality we all have to face head-on." in deck_text
    for term_label in ("Frontier cloud", "token", "open-weight", "sovereign"):
        assert re.search(
            rf'<button[^>]*class="term"[^>]*>{re.escape(term_label)}</button>',
            deck_html,
        ), f"Missing interactive .term tooltip for {term_label!r} in hero.deck"


def test_playwright_logo_and_responsive_dark_light_modes(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", r"C:\Users\Dion\AppData\Local\ms-playwright")
    sync_api = pytest.importorskip("playwright.sync_api")

    db_path = tmp_path / "waitlist.sqlite3"
    server = site_server.create_server(
        dist_dir=built_dist,
        db_path=db_path,
        host="127.0.0.1",
        port=0,
    )
    host, port = server.server_address[:2]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://{host}:{port}"

    viewports = [
        ("desktop", {"width": 1440, "height": 900}),
        ("ipad", {"width": 820, "height": 1180}),
        ("iphone", {"width": 390, "height": 844}),
    ]

    try:
        with sync_api.sync_playwright() as p:
            browser = p.chromium.launch()
            for vp_name, vp_size in viewports:
                for theme in ("dark", "light"):
                    context = browser.new_context(viewport=vp_size)
                    page = context.new_page()
                    # Pre-select Nerd mode (0) and requested theme so hero & brand mark are visible
                    page.add_init_script(
                        f"window.localStorage.setItem('wolfepack-home-mode', 'nerd');"
                        f"window.localStorage.setItem('wolfepack-theme', '{theme}');"
                    )
                    page.goto(f"{base}/", wait_until="networkidle")

                    metrics = page.evaluate(
                        """() => {
                            const img = document.querySelector('.brand-mark img.brand-mark-img');
                            const rect = img ? img.getBoundingClientRect() : null;
                            const h1 = document.querySelector('#home-mode-nerd h1');
                            return {
                                hasImg: !!img,
                                complete: img ? img.complete : false,
                                naturalWidth: img ? img.naturalWidth : 0,
                                renderedW: rect ? rect.width : 0,
                                renderedH: rect ? rect.height : 0,
                                scrollWidth: document.documentElement.scrollWidth,
                                clientWidth: document.documentElement.clientWidth,
                                h1Text: h1 ? h1.textContent.trim() : '',
                                theme: document.documentElement.getAttribute('data-theme'),
                            };
                        }"""
                    )
                    assert metrics["hasImg"], f"{vp_name}/{theme}: missing .brand-mark-img"
                    assert metrics["complete"] and metrics["naturalWidth"] > 0, (
                        f"{vp_name}/{theme}: Option B logo failed to load ({metrics})"
                    )
                    assert metrics["renderedW"] >= 24 and metrics["renderedH"] >= 24
                    assert metrics["scrollWidth"] <= metrics["clientWidth"] + 1, (
                        f"{vp_name}/{theme}: horizontal overflow {metrics['scrollWidth']} > {metrics['clientWidth']}"
                    )
                    assert "AI Is Here." in metrics["h1Text"]

                    if vp_name == "desktop" and theme == "dark":
                        page.goto(f"{base}/manifesto", wait_until="networkidle")
                        man = page.evaluate(
                            """() => {
                                const img = document.querySelector('.manifesto-brand-mark img.brand-mark-img');
                                return {
                                    hasImg: !!img,
                                    complete: img ? img.complete : false,
                                    naturalWidth: img ? img.naturalWidth : 0,
                                };
                            }"""
                        )
                        assert man["hasImg"] and man["complete"] and man["naturalWidth"] > 0

                    context.close()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        del server
        gc.collect()
