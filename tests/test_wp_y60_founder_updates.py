"""Tests for bundled founder page updates: wp-y60, wp-bu5, wp-fdu."""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import re
import shutil
import struct
import subprocess
import sys
import threading
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
STATIC_DIR = SITE_DIR / "static"
PREVIEW_DIR = pathlib.Path("C:/code/.wolfepack-tmp/preview-wp-y60")


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wolfepack_site_build_y60", SITE_DIR / "build.py")
site_server = _load_module("wolfepack_site_server_y60", SITE_DIR / "server.py")

from tests._isolation import launch_chromium_hermetic  # noqa: E402


@pytest.fixture(scope="module")
def built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wolfepack_site_y60")
    site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=STATIC_DIR,
        out_dir=out_dir,
    )
    return out_dir


def _start_server(dist_dir: pathlib.Path, db_path: pathlib.Path) -> tuple[Any, str]:
    srv = site_server.create_server(
        dist_dir=dist_dir,
        db_path=db_path,
        host="127.0.0.1",
        port=0,
        log_stream=io.StringIO(),
    )
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _parse_jpeg_markers(data: bytes) -> list[int]:
    assert data[:2] == b"\xff\xd8", "Not a valid JPEG (missing SOI)"
    markers: list[int] = []
    i = 2
    while i < len(data) - 1:
        assert data[i] == 0xFF, f"Expected 0xFF marker prefix at offset {i}"
        m = data[i + 1]
        if m == 0xDA:  # Start of Scan
            break
        if m in (0xD8, 0xD9, 0x01) or 0xD0 <= m <= 0xD7:
            markers.append(m)
            i += 2
            continue
        length = struct.unpack(">H", data[i + 2 : i + 4])[0]
        markers.append(m)
        i += 2 + length
    return markers


def test_founder_assets_exist_optimized_and_metadata_stripped() -> None:
    hugo_night = STATIC_DIR / "founder-dion.jpg"
    dion_avatar = STATIC_DIR / "founder-dion-avatar.jpg"
    hugo_beach = STATIC_DIR / "founder-hugo-beach.jpg"

    assert hugo_night.is_file()
    assert dion_avatar.is_file()
    assert hugo_beach.is_file()

    assert hugo_beach.stat().st_size <= 180 * 1024, (
        f"founder-hugo-beach.jpg exceeds 180 KB: {hugo_beach.stat().st_size} bytes"
    )

    forbidden_markers = set(range(0xE1, 0xF0)) | {0xFE}
    sensitive_tokens = (
        b"Exif",
        b"GPS",
        b"Apple",
        b"iPhone",
        b"IMG_3579",
        b"http://ns.adobe.com",
    )

    for asset in (dion_avatar, hugo_beach):
        raw = asset.read_bytes()
        markers = _parse_jpeg_markers(raw)
        bad = [f"0xFF{m:02X}" for m in markers if m in forbidden_markers]
        assert not bad, f"{asset.name} contains forbidden metadata markers: {bad}"
        lower = raw.lower()
        found = [tok.decode() for tok in sensitive_tokens if tok.lower() in lower]
        assert not found, f"{asset.name} contains sensitive metadata strings: {found}"


def test_founder_html_search_index_and_csp(built_dist: pathlib.Path) -> None:
    founder_html = (built_dist / "founder" / "index.html").read_text(encoding="utf-8")

    # wp-bu5: ADLC copy fix while leaving hero.lead intact
    assert "Why I&rsquo;m Evolving the <em>Agent Development Lifecycle</em>" in founder_html
    assert "Why I Built the" not in founder_html
    assert "I built WolfeDen to carry that same instinct" in founder_html

    # wp-y60: Dion avatar inside caption wrapper + copy-edit attributes preserved
    caption_match = re.search(
        r'<figcaption class="founder-portrait-caption">(.*?)</figcaption>',
        founder_html,
        re.DOTALL,
    )
    assert caption_match is not None
    caption_html = caption_match.group(1)
    assert "founder-dion-avatar.jpg" in caption_html
    assert 'class="founder-dion-avatar"' in caption_html
    assert 'class="founder-portrait-caption-text"' in caption_html
    assert 'data-copy-key="founder.portrait.name"' in caption_html
    assert 'data-copy-key="founder.portrait.meta"' in caption_html

    # wp-fdu: both Hugo photos + switcher + preserved paw tooltip
    media_match = re.search(
        r'<div class="founder-portrait-media"[^>]*>(.*?)</figcaption>',
        founder_html,
        re.DOTALL,
    )
    assert media_match is not None
    media_html = media_match.group(1)
    assert "data-hugo-gallery" in founder_html
    assert "founder-dion.jpg" in media_html
    assert "founder-hugo-beach.jpg" in media_html
    assert 'class="founder-portrait-frame"' in media_html
    assert 'class="founder-photo-switcher"' in media_html
    assert 'data-hugo-photo-btn="night"' in media_html
    assert 'data-hugo-photo-btn="beach"' in media_html
    assert 'class="founder-paw-wrap"' in media_html
    assert 'id="hugo-tooltip"' in media_html
    assert 'data-copy-key="founder.hugo.tooltip"' in media_html
    assert 'data-copy-key="founder.hero.title"' in founder_html

    # Strict CSP: zero inline <script> bodies and zero inline style="..." attributes
    for script_tag in re.finditer(r"<script\b([^>]*)>(.*?)</script>", founder_html, re.DOTALL | re.IGNORECASE):
        attrs, body = script_tag.group(1), script_tag.group(2)
        assert re.search(r"\bsrc=", attrs, re.IGNORECASE) is not None, (
            f"Found inline <script> without src on /founder: {body[:80]!r}"
        )
        assert body.strip() == "", f"Found inline script body on /founder: {body[:80]!r}"
    assert re.search(r'\bstyle\s*=\s*"', founder_html, re.IGNORECASE) is None, (
        "Found inline style attribute on /founder"
    )

    # Search index mirror updated
    search_index_raw = (built_dist / "search-index.json").read_text(encoding="utf-8")
    search_index = json.loads(search_index_raw)
    entries = search_index["entries"] if isinstance(search_index, dict) else search_index
    founder_entry = next(e for e in entries if e.get("route") == "/founder")
    assert any(
        "Why I'm Evolving the Agent Development Lifecycle" in h
        for h in founder_entry["headings"]
    )
    assert "Why I Built the" not in search_index_raw

    # app.js encoding, LF, syntax, and zero innerHTML inside switcher
    app_js_path = STATIC_DIR / "app.js"
    app_bytes = app_js_path.read_bytes()
    assert not app_bytes.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in app_bytes
    app_text = app_bytes.decode("utf-8")
    fn_start = app_text.index("function initFounderPhotoSwitcher()")
    fn_end = app_text.index("function initCommitTicker()")
    assert "innerHTML" not in app_text[fn_start:fn_end]
    node = shutil.which("node")
    if node:
        proc = subprocess.run([node, "--check", str(app_js_path)], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


def test_founder_photo_switcher_and_screenshots_e2e(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    playwright = pytest.importorskip("playwright.sync_api")
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    srv, base = _start_server(built_dist, tmp_path / "founder_y60_e2e.db")
    try:
        with playwright.sync_playwright() as p:
            browser = launch_chromium_hermetic(p)
            try:
                # 1. Desktop Dark: Night default
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.goto(f"{base}/founder", wait_until="networkidle")

                night_btn = page.locator('[data-hugo-photo-btn="night"]')
                beach_btn = page.locator('[data-hugo-photo-btn="beach"]')
                gallery = page.locator("[data-hugo-gallery]")
                night_img = page.locator('[data-hugo-photo="night"]')
                beach_img = page.locator('[data-hugo-photo="beach"]')

                assert gallery.get_attribute("data-active-photo") == "night"
                assert night_btn.get_attribute("aria-pressed") == "true"
                assert beach_btn.get_attribute("aria-pressed") == "false"
                assert night_img.evaluate("el => getComputedStyle(el).opacity") == "1"
                assert beach_img.evaluate("el => getComputedStyle(el).opacity") == "0"

                # Zero overflow and zero control overlap at 1440px
                overflow_1440 = page.evaluate(
                    "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                )
                assert overflow_1440 <= 1, f"1440px overflow: {overflow_1440}px"
                page.screenshot(path=str(PREVIEW_DIR / "desktop-dark.png"))

                # Toggle theme to Light (before any manual selection) -> auto-switches to Beach
                page.locator("[data-theme-toggle]").first.click()
                page.wait_for_timeout(300)
                assert page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "light"
                assert gallery.get_attribute("data-active-photo") == "beach"
                assert beach_btn.get_attribute("aria-pressed") == "true"
                assert beach_img.evaluate("el => getComputedStyle(el).opacity") == "1"
                assert night_img.evaluate("el => getComputedStyle(el).opacity") == "0"
                page.screenshot(path=str(PREVIEW_DIR / "desktop-light.png"))

                # Manual toggle to Night locks preference across theme switch
                night_btn.click()
                page.wait_for_timeout(300)
                assert gallery.get_attribute("data-user-selected") == "true"
                assert gallery.get_attribute("data-active-photo") == "night"
                assert night_btn.get_attribute("aria-pressed") == "true"

                # Switch theme back to Dark and Light — manual Night selection persists
                page.locator("[data-theme-toggle]").first.click()
                page.wait_for_timeout(100)
                page.locator("[data-theme-toggle]").first.click()
                page.wait_for_timeout(300)
                assert gallery.get_attribute("data-active-photo") == "night"
                assert night_img.evaluate("el => getComputedStyle(el).opacity") == "1"

                # Keyboard ArrowRight switches to Beach and moves focus
                night_btn.focus()
                page.keyboard.press("ArrowRight")
                page.wait_for_timeout(300)
                assert gallery.get_attribute("data-active-photo") == "beach"
                assert beach_btn.get_attribute("aria-pressed") == "true"
                assert page.evaluate("() => document.activeElement.getAttribute('data-hugo-photo-btn')") == "beach"

                # Hugo paw tooltip opens cleanly and stays unclipped
                paw_btn = page.locator(".founder-paw-btn")
                paw_btn.click()
                page.wait_for_timeout(200)
                assert paw_btn.get_attribute("aria-expanded") == "true"
                tooltip = page.locator("#hugo-tooltip")
                assert tooltip.evaluate("el => getComputedStyle(el).visibility") == "visible"
                assert tooltip.evaluate("el => getComputedStyle(el).opacity") == "1"
                # Close tooltip
                paw_btn.click()

                # Tablet 820px overflow check
                page.set_viewport_size({"width": 820, "height": 1180})
                page.wait_for_timeout(150)
                overflow_820 = page.evaluate(
                    "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                )
                assert overflow_820 <= 1, f"820px overflow: {overflow_820}px"
                ctx.close()

                # 2. Fresh Light-theme Mobile 390px: Beach default, >=44px touch targets, no overlap
                mctx = browser.new_context(viewport={"width": 390, "height": 844})
                mctx.add_init_script(
                    "try { localStorage.setItem('wolfepack-theme', 'light'); } catch (e) {}"
                )
                mpage = mctx.new_page()
                mpage.goto(f"{base}/founder", wait_until="networkidle")
                mpage.wait_for_timeout(250)

                assert mpage.evaluate("() => document.documentElement.getAttribute('data-theme')") == "light"
                assert mpage.locator("[data-hugo-gallery]").get_attribute("data-active-photo") == "beach"
                overflow_390 = mpage.evaluate(
                    "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                )
                assert overflow_390 <= 1, f"390px overflow: {overflow_390}px"

                sw_box = mpage.locator(".founder-photo-switcher").bounding_box()
                paw_box = mpage.locator(".founder-paw-wrap").bounding_box()
                tab_box = mpage.locator('[data-hugo-photo-btn="beach"]').bounding_box()
                assert sw_box is not None and paw_box is not None and tab_box is not None
                assert tab_box["height"] >= 44, f"Mobile tab height < 44px: {tab_box['height']}"
                assert sw_box["x"] + sw_box["width"] + 8 <= paw_box["x"], (
                    f"Switcher collides with paw button on 390px: {sw_box} vs {paw_box}"
                )

                mpage.locator(".founder-portrait-card").scroll_into_view_if_needed()
                mpage.wait_for_timeout(150)
                mpage.screenshot(path=str(PREVIEW_DIR / "mobile-light.png"))
                mctx.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
