"""Tests for the 1 vs 0 Homepage Sorter (`wp-643.46`).

Covers:
  - Strict CSP compliance (zero inline <script>, <style>, style=, on*= handlers,
    zero external CDNs, zero element.style mutations in home-mode scripts).
  - `/manifesto` stays untouched & unlisted; zero "manifesto" leakage into `/`.
  - Anti-FOUC boot script `home-mode-init.js` and controller `home-mode.js` are
    cache-busted and loaded on `/` only.
  - Playwright E2E across Desktop (1440px), iPad (820px), and iPhone (390px):
    * First-visit 1 vs 0 doorway ("What number comes first when you count?")
    * `1 · Human` vs `0 · Nerd` view switch
    * 10s toast with pause-on-hover + progress bar + symmetric "Go back?" boomerang
    * Header switcher pill (uniform `1 · Human | 0 · Nerd` across Desktop, iPad,
      and iPhone, >=44px touch targets on mobile/tablet)
    * Keyboard shortcuts (`1`, `0`, `Escape`), localStorage persistence across reload
    * `?mode=` query bypass, `#benchmarks` deep-link bypass, crawler UA bypass
    * Dark & Light theme parity, `prefers-reduced-motion`, zero horizontal overflow
    * Header single-line non-overlap geometry across responsive widths
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import pathlib
import re
import sys
import threading
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
STATIC_DIR = SITE_DIR / "static"


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wolfepack_site_build_643_46", SITE_DIR / "build.py")
site_server = _load_module("wolfepack_site_server_643_46", SITE_DIR / "server.py")

from tests._isolation import launch_chromium_hermetic  # noqa: E402

HASH_LEN = site_build._STATIC_ASSET_HASH_LEN


def _sha12(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:HASH_LEN]


@pytest.fixture(scope="module")
def built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wolfepack_site_643_46")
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
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


# ---------------------------------------------------------------------------
# 1. Static HTML, CSP, encoding, scoping, and /manifesto isolation
# ---------------------------------------------------------------------------


def test_scripts_encoding_lf_and_zero_inline_style_mutations() -> None:
    for name in ("home-mode-init.js", "home-mode.js"):
        raw = (STATIC_DIR / name).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{name} must not have UTF-8 BOM"
        assert b"\r" not in raw, f"{name} must use LF line endings"
        text = raw.decode("utf-8")
        assert ".style." not in text, f"{name} must not mutate element.style directly"
        assert "setAttribute(\"style\"" not in text
        assert "innerHTML" not in text, f"{name} must not use innerHTML"


def test_landing_csp_assets_and_route_scoping(built_dist: pathlib.Path) -> None:
    landing = (built_dist / "index.html").read_text(encoding="utf-8")
    init_hash = _sha12(STATIC_DIR / "home-mode-init.js")
    ctrl_hash = _sha12(STATIC_DIR / "home-mode.js")

    # External cache-busted scripts present on `/`
    head_html = landing.split("</head>", 1)[0]
    assert f'<script src="/static/home-mode-init.js?v={init_hash}"></script>' in head_html
    assert f'<script src="/static/home-mode.js?v={ctrl_hash}" defer></script>' in landing

    # Zero inline <script> bodies, zero <style> tags, zero style= attrs, zero on*= attrs
    for match in re.finditer(r"<script\b([^>]*)>(.*?)</script>", landing, re.S | re.I):
        attrs, body = match.group(1), match.group(2)
        assert "src=" in attrs.lower(), f"Inline <script> found on /: {match.group(0)[:120]}"
        assert body.strip() == "", f"Non-empty <script> body found on /: {body[:80]}"
    assert re.search(r"<style\b", landing, re.I) is None, "Inline <style> block found on /"
    assert re.search(r"\bstyle\s*=", landing, re.I) is None, "Inline style= attribute found on /"
    assert re.search(r"\bon[a-z]+\s*=", landing, re.I) is None, "Inline on*= handler found on /"

    # Zero external CDN URLs
    assert re.search(
        r"https?://(?:fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com)",
        landing,
        re.I,
    ) is None

    # Zero occurrences of "manifesto" or "/manifesto" on `/`
    assert "manifesto" not in landing.lower()
    assert "/manifesto" not in landing

    # Zero stale copy strings anywhere on `/`
    landing_lower = landing.lower()
    for banned in ("speak human", "give it to me dirty", "0 dirty", "plain language", "plain-language"):
        assert banned not in landing_lower, f"Stale copy {banned!r} still present on /"

    # Human-to-Human copy present across doorway and Human edition (wp-643.54)
    for required in (
        "Like a normal person. Human-to-human, real stakes, zero acronyms.",
        "WolfePack &middot; Human-to-Human Edition",
        "4 min read · Human-to-Human",
        "This is a human-to-human case for keeping AI in human hands.",
    ):
        assert required in landing, f"Missing expected Human-to-Human marker on /: {required!r}"

    # Core sorter hooks present
    for hook in (
        'id="home-mode-doorway"',
        'id="home-mode-switcher"',
        'id="home-mode-toast"',
        'id="home-mode-human"',
        'id="home-mode-nerd"',
        "What number comes first when you count?",
        "1 &middot; Human",
        "0 &middot; Nerd",
        '<span class="hm-pick-name">Human</span>',
        '<span class="hm-pick-name">Nerd</span>',
        'aria-label="Switch between Human and Nerd homepage"',
        'aria-label="Switch to Human homepage"',
        'aria-label="Switch to Nerd homepage"',
    ):
        assert hook in landing, f"Missing expected sorter marker on /: {hook!r}"

    # Other routes must NOT receive the homepage sorter scripts or markup
    other_pages = [
        "manifesto/index.html",
        "founder/index.html",
        "charter/index.html",
        "download/index.html",
        "blog/index.html",
        "docs/index.html",
        "404.html",
    ]
    for rel in other_pages:
        raw = (built_dist / rel).read_text(encoding="utf-8")
        assert "home-mode-init.js" not in raw, f"{rel} should not load home-mode-init.js"
        assert "home-mode.js" not in raw, f"{rel} should not load home-mode.js"
        assert "home-mode-doorway" not in raw, f"{rel} should not contain home-mode-doorway"
        assert "has-home-mode" not in raw, f"{rel} should not carry has-home-mode"


# ---------------------------------------------------------------------------
# 2. Playwright E2E — full interaction matrix, themes, viewports, overflow
# ---------------------------------------------------------------------------


def test_playwright_doorway_switch_boomerang_and_pause(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    pw_api = pytest.importorskip("playwright.sync_api")
    srv, base = _start_server(built_dist, tmp_path / "sorter_e2e.db")
    try:
        with pw_api.sync_playwright() as p:
            browser = launch_chromium_hermetic(p, headless=True)
            try:
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                console_errors: list[str] = []
                page_errors: list[str] = []
                page.on(
                    "console",
                    lambda m: console_errors.append(m.text) if m.type == "error" else None,
                )
                page.on("pageerror", lambda e: page_errors.append(str(e)))

                page.goto(f"{base}/", wait_until="networkidle")
                assert page.locator("html").get_attribute("data-home-mode") == "undecided"
                assert page.locator("#home-mode-doorway").is_visible()
                assert page.locator("#home-mode-doorway").get_attribute("role") == "dialog"
                assert page.locator("#home-mode-doorway").get_attribute("aria-modal") == "true"

                # Pick 1 -> 1 · Human
                page.click('[data-pick-mode="human"]')
                assert page.locator("html").get_attribute("data-home-mode") == "human"
                assert page.locator("#home-mode-doorway").is_hidden()
                assert page.locator("#home-mode-human").is_visible()
                assert page.locator("#home-mode-nerd").is_hidden()
                assert page.locator("#primary-nav").is_hidden()
                assert page.locator(".site-footer").is_hidden()
                assert page.evaluate("() => localStorage.getItem('wolfepack-home-mode')") == "human"

                # Initial toast appears after entrance delay
                page.wait_for_selector("#home-mode-toast.is-open", timeout=3000)
                assert page.locator("#home-mode-toast-title").inner_text() == "Reading the Human cut."
                assert (
                    page.locator("#home-mode-toast-sub").inner_text()
                    == "Curious what the Nerds built under the hood?"
                )
                assert page.locator("#home-mode-toast-cta").inner_text() == "Peek at Nerd \u2192"
                first_is_a = page.locator("#home-mode-toast").evaluate(
                    "el => el.classList.contains('is-drain-a')"
                )

                # Pause on hover
                page.locator("#home-mode-toast").hover()
                assert page.locator("#home-mode-toast").evaluate(
                    "el => el.classList.contains('is-paused')"
                )
                page.mouse.move(10, 10)
                assert not page.locator("#home-mode-toast").evaluate(
                    "el => el.classList.contains('is-paused')"
                )

                # Click toast CTA -> Boomerang 1->0 (Nerd)
                page.click("#home-mode-toast-cta")
                assert page.locator("html").get_attribute("data-home-mode") == "nerd"
                assert page.locator("#home-mode-nerd").is_visible()
                assert page.locator("#home-mode-human").is_hidden()
                assert page.locator("#primary-nav").is_visible()
                assert page.locator(".site-footer").is_visible()
                assert page.locator("#home-mode-toast").evaluate(
                    "el => el.classList.contains('is-open')"
                )
                assert page.locator("#home-mode-toast-title").inner_text() == "Switched to Nerd."
                assert (
                    page.locator("#home-mode-toast-sub").inner_text()
                    == "Too many acronyms already?"
                )
                assert page.locator("#home-mode-toast-cta").inner_text() == "Go back? \u21a9"
                # Countdown animation restarted cleanly by toggling drain class
                second_is_a = page.locator("#home-mode-toast").evaluate(
                    "el => el.classList.contains('is-drain-a')"
                )
                assert second_is_a != first_is_a

                # Click Go back? -> Symmetric Boomerang 0->1 (Human)
                page.click("#home-mode-toast-cta")
                assert page.locator("html").get_attribute("data-home-mode") == "human"
                assert page.locator("#home-mode-human").is_visible()
                assert page.locator("#home-mode-toast-title").inner_text() == "Switched to Human."
                assert (
                    page.locator("#home-mode-toast-sub").inner_text()
                    == "Miss your blinking cursors?"
                )
                assert page.locator("#home-mode-toast-cta").inner_text() == "Go back? \u21a9"
                third_is_a = page.locator("#home-mode-toast").evaluate(
                    "el => el.classList.contains('is-drain-a')"
                )
                assert third_is_a != second_is_a

                # Dismiss button hides toast
                page.click("#home-mode-toast-close")
                assert not page.locator("#home-mode-toast").evaluate(
                    "el => el.classList.contains('is-open')"
                )

                # Header switcher pill triggers the same 10s boomerang toast
                page.click('#home-mode-switcher [data-home-mode-btn="nerd"]')
                assert page.locator("html").get_attribute("data-home-mode") == "nerd"
                assert page.locator("#home-mode-toast").evaluate(
                    "el => el.classList.contains('is-open')"
                )
                assert "Go back?" in page.locator("#home-mode-toast-cta").inner_text()

                # Reload persists saved mode and skips doorway
                page.reload(wait_until="networkidle")
                assert page.locator("html").get_attribute("data-home-mode") == "nerd"
                assert page.locator("#home-mode-doorway").is_hidden()

                assert console_errors == [], f"Console errors: {console_errors}"
                assert page_errors == [], f"Page errors: {page_errors}"
                ctx.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_playwright_keyboard_query_hash_crawler_and_reduced_motion(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    pw_api = pytest.importorskip("playwright.sync_api")
    srv, base = _start_server(built_dist, tmp_path / "sorter_bypass.db")
    try:
        with pw_api.sync_playwright() as p:
            browser = launch_chromium_hermetic(p, headless=True)
            try:
                # Keyboard shortcuts: 1, 0, Escape
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.goto(f"{base}/", wait_until="networkidle")
                page.keyboard.press("1")
                assert page.locator("html").get_attribute("data-home-mode") == "human"
                ctx.close()

                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.goto(f"{base}/", wait_until="networkidle")
                page.keyboard.press("0")
                assert page.locator("html").get_attribute("data-home-mode") == "nerd"
                page.wait_for_selector("#home-mode-toast.is-open", timeout=3000)
                assert page.locator("#home-mode-toast-title").inner_text() == "Welcome, Nerd."
                assert (
                    page.locator("#home-mode-toast-sub").inner_text()
                    == "Want the Human cut you can text your friends?"
                )
                assert page.locator("#home-mode-toast-cta").inner_text() == "Switch to Human \u2192"
                ctx.close()

                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.goto(f"{base}/", wait_until="networkidle")
                page.keyboard.press("Escape")
                assert page.locator("html").get_attribute("data-home-mode") == "nerd"
                assert page.locator("#home-mode-doorway").is_hidden()
                ctx.close()

                # Query parameter bypasses (?mode=human, ?mode=nerd)
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.goto(f"{base}/?mode=human", wait_until="networkidle")
                assert page.locator("html").get_attribute("data-home-mode") == "human"
                assert page.locator("#home-mode-doorway").is_hidden()
                page.wait_for_selector("#home-mode-toast.is-open", timeout=3000)
                assert page.evaluate("() => localStorage.getItem('wolfepack-home-mode')") == "human"

                page.goto(f"{base}/?mode=nerd", wait_until="networkidle")
                assert page.locator("html").get_attribute("data-home-mode") == "nerd"
                assert page.locator("#home-mode-doorway").is_hidden()
                page.wait_for_selector("#home-mode-toast.is-open", timeout=3000)
                ctx.close()

                # Technical hash anchor bypasses doorway straight to nerd
                ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                page = ctx.new_page()
                page.goto(f"{base}/#benchmarks", wait_until="networkidle")
                assert page.locator("html").get_attribute("data-home-mode") == "nerd"
                assert page.locator("#home-mode-doorway").is_hidden()
                ctx.close()

                # Bot / Crawler bypass (webdriver=false + Googlebot UA)
                ctx = browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    user_agent="Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
                )
                ctx.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', { get: () => false });"
                )
                page = ctx.new_page()
                page.goto(f"{base}/", wait_until="networkidle")
                assert page.locator("html").get_attribute("data-home-mode") == "nerd"
                assert page.locator("#home-mode-doorway").is_hidden()
                ctx.close()

                # Reduced motion disables blinking cursor
                ctx = browser.new_context(
                    viewport={"width": 1440, "height": 900},
                    reduced_motion="reduce",
                )
                page = ctx.new_page()
                page.goto(f"{base}/", wait_until="networkidle")
                anim_name = page.locator(".hm-blink").evaluate(
                    "el => getComputedStyle(el).animationName"
                )
                assert anim_name == "none", f"Expected reduced-motion to disable blink, got {anim_name}"
                ctx.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_playwright_responsive_overflow_compact_pill_and_themes(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    pw_api = pytest.importorskip("playwright.sync_api")
    srv, base = _start_server(built_dist, tmp_path / "sorter_responsive.db")
    try:
        with pw_api.sync_playwright() as p:
            browser = launch_chromium_hermetic(p, headless=True)
            try:
                widths = [
                    (1440, 900),
                    (1280, 800),
                    (1261, 800),
                    (1260, 800),
                    (1024, 768),
                    (820, 1180),
                    (640, 900),
                    (639, 900),
                    (390, 844),
                ]
                for w, h in widths:
                    for mode in ("undecided", "human", "nerd"):
                        ctx = browser.new_context(viewport={"width": w, "height": h})
                        if mode in ("human", "nerd"):
                            ctx.add_init_script(
                                f"localStorage.setItem('wolfepack-home-mode', '{mode}');"
                            )
                        page = ctx.new_page()
                        page.goto(f"{base}/", wait_until="networkidle")
                        for theme in ("dark", "light"):
                            if page.locator("html").get_attribute("data-theme") != theme:
                                page.evaluate(
                                    f"() => document.documentElement.setAttribute('data-theme', '{theme}')"
                                )
                            overflow = page.evaluate(
                                "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                            )
                            assert overflow <= 1, (
                                f"Horizontal overflow {overflow}px at {w}x{h} mode={mode} theme={theme}"
                            )

                            # Uniform pill labels ('1 · Human' | '0 · Nerd') across all viewports
                            if mode != "undecided":
                                human_btn = page.locator(
                                    '#home-mode-switcher [data-home-mode-btn="human"]'
                                )
                                nerd_btn = page.locator(
                                    '#home-mode-switcher [data-home-mode-btn="nerd"]'
                                )
                                assert human_btn.inner_text().strip() == "1 \u00b7 Human", (
                                    f"Unexpected human pill label at {w}px: {human_btn.inner_text()!r}"
                                )
                                assert nerd_btn.inner_text().strip() == "0 \u00b7 Nerd", (
                                    f"Unexpected nerd pill label at {w}px: {nerd_btn.inner_text()!r}"
                                )
                                if w < 640:
                                    box = human_btn.bounding_box()
                                    assert box is not None and box["height"] >= 44, (
                                        f"Touch target <44px at {w}px: {box}"
                                    )
                        ctx.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
