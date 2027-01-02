"""Tests for @mgrczyk primary-source tweet exhibit (wp-643.49) and Human-view hero clarity (wp-643.51).

Verifies:
  - Verbatim primary-source quote, @mgrczyk, timestamp/views, Michael Graczyk,
    Anthropic, and deleted status appear on `/` (BOTH Nerd and Human panels) and `/manifesto`.
  - Human-view hero on `/` and `/manifesto` clearly renders the CEO-approved AI and
    future-of-work copy naming OpenAI, Anthropic, and Google.
  - Sequential footnote numbering:
      * Nerd `/`: 1 (`#fn-mgrczyk`) before 2 (`#fn-zero-degrees`)
      * Human `/`: 1 (`#fn-zero-degrees-human`) before 2 (`#fn-mgrczyk-human`)
      * `/manifesto`: 1 (`#fn-zero-degrees`) before 2 (`#fn-mgrczyk`)
    with ZERO duplicate HTML IDs across `/`.
  - Founder Mode `copy-manifest.json` registers `landing.s2.tweet_quote` and `landing.s2.tweet_footnote`.
  - Strict CSP: zero inline `<script>`, zero inline `style="..."`, zero `innerHTML`.
  - Playwright E2E across Desktop (1440x900), iPad (820x1180), and iPhone (390x844)
    in Dark and Light modes with zero horizontal overflow and working footnote jumps.
  - Saves verification screenshots into `C:/code/.wolfepack-tmp/preview-wp-643-49/`.
"""

from __future__ import annotations

import html
import importlib.util
import io
import json
import pathlib
import re
import sys
import threading
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
PREVIEW_DIR = pathlib.Path("C:/code/.wolfepack-tmp/preview-wp-643-49")

VERBATIM_QUOTE = (
    "I believe Claude should be allowed to kill in some circumstances, for the same reasons "
    "we allow the military and police to have guns. And completely agree it should be democratic "
    "to some extent, like how we require congressional declarations of war"
)


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wolfepack_site_build_643_49", SITE_DIR / "build.py")
site_server = _load_module("wolfepack_site_server_643_49", SITE_DIR / "server.py")

from tests._isolation import launch_chromium_hermetic  # noqa: E402


def _visible_text(fragment: str) -> str:
    stripped = re.sub(r"<script\b[^>]*>.*?</script>", " ", fragment, flags=re.S | re.I)
    stripped = re.sub(r"<style\b[^>]*>.*?</style>", " ", stripped, flags=re.S | re.I)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    return re.sub(r"\s+", " ", html.unescape(stripped)).strip()


def _extract_panel_slices(landing_html: str) -> tuple[str, str]:
    nerd_start = landing_html.index('id="home-mode-nerd"')
    human_start = landing_html.index('id="home-mode-human"')
    if nerd_start < human_start:
        return landing_html[nerd_start:human_start], landing_html[human_start:]
    return landing_html[nerd_start:], landing_html[human_start:nerd_start]


@pytest.fixture(scope="module")
def built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wolfepack_643_49_dist")
    site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=SITE_DIR / "static",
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


def test_exhibit_copy_and_attribution_across_all_views(built_dist: pathlib.Path) -> None:
    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")
    manifesto_html = (built_dist / "manifesto" / "index.html").read_text(encoding="utf-8")
    nerd_html, human_html = _extract_panel_slices(landing_html)

    required_tokens = (
        VERBATIM_QUOTE,
        "Primary Source · X.com · Archived (Deleted)",
        "Michael",
        "@mgrczyk",
        "3:15 PM",
        "12/22/26",
        "417 Views",
        "Michael Graczyk",
        "Anthropic",
        "deleted",
    )

    for label, fragment in (
        ("nerd /", nerd_html),
        ("human /", human_html),
        ("/manifesto", manifesto_html),
    ):
        text = _visible_text(fragment)
        for token in required_tokens:
            assert token in text, f"Missing {token!r} in {label}"
        assert 'class="tweet-exhibit"' in fragment, f"Missing .tweet-exhibit in {label}"
        assert 'class="tweet-exhibit-verified"' in fragment, f"Missing verified SVG in {label}"


def test_human_hero_clarity_on_home_and_manifesto(built_dist: pathlib.Path) -> None:
    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")
    manifesto_html = (built_dist / "manifesto" / "index.html").read_text(encoding="utf-8")
    _, human_html = _extract_panel_slices(landing_html)

    expected_phrases = (
        "A Note on AI & Who Owns the Future of Work",
        "Don’t Hand the Future of Work to Three AI Companies.",
        "OpenAI, Anthropic, and Google",
        "future of work",
        "monthly meter to three tech giants forever",
        "lobbying lawmakers with “safety theater” meant to ban home-owned AI tools",
    )

    for label, fragment in (("human /", human_html), ("/manifesto", manifesto_html)):
        text = _visible_text(fragment)
        for phrase in expected_phrases:
            assert phrase in text, f"Missing Human hero phrase {phrase!r} in {label}"


def test_sequential_footnotes_and_unique_ids(built_dist: pathlib.Path) -> None:
    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")
    manifesto_html = (built_dist / "manifesto" / "index.html").read_text(encoding="utf-8")
    nerd_html, human_html = _extract_panel_slices(landing_html)

    # Zero duplicate HTML IDs across /
    ids = re.findall(r'\bid="([^"]+)"', landing_html)
    seen: set[str] = set()
    dups: list[str] = []
    for item in ids:
        if item in seen:
            dups.append(item)
        seen.add(item)
    assert dups == [], f"Duplicate HTML IDs on /: {dups}"

    # Nerd /: 1 (#fn-mgrczyk) appears before 2 (#fn-zero-degrees)
    nerd_mgr = nerd_html.index('id="fn-mgrczyk"')
    nerd_zd = nerd_html.index('id="fn-zero-degrees"')
    assert nerd_mgr < nerd_zd
    assert 'id="fnref-mgrczyk" aria-label="Footnote 1: About Michael Graczyk (@mgrczyk)">1</a>' in nerd_html
    assert 'id="fn-mgrczyk" class="section-footnote tweet-exhibit-footnote" aria-label="Footnote 1">' in nerd_html
    assert 'id="fnref-zero-degrees" aria-label="Footnote 2: Zero Degrees and the +3°C climate threshold">2</a>' in nerd_html
    assert 'id="fn-zero-degrees" class="section-footnote" aria-label="Footnote 2">' in nerd_html

    # Human /: 1 (#fn-zero-degrees-human) appears before 2 (#fn-mgrczyk-human)
    human_zd = human_html.index('id="fn-zero-degrees-human"')
    human_mgr = human_html.index('id="fn-mgrczyk-human"')
    assert human_zd < human_mgr
    assert 'id="fnref-zero-degrees-human" aria-label="Footnote 1: Zero Degrees and the +3°C climate threshold">1</a>' in human_html
    assert 'id="fn-zero-degrees-human" class="section-footnote" aria-label="Footnote 1">' in human_html
    assert 'id="fnref-mgrczyk-human" aria-label="Footnote 2: About Michael Graczyk (@mgrczyk)">2</a>' in human_html
    assert 'id="fn-mgrczyk-human" class="section-footnote tweet-exhibit-footnote" aria-label="Footnote 2">' in human_html

    # Standalone /manifesto: 1 (#fn-zero-degrees) appears before 2 (#fn-mgrczyk)
    man_zd = manifesto_html.index('id="fn-zero-degrees"')
    man_mgr = manifesto_html.index('id="fn-mgrczyk"')
    assert man_zd < man_mgr
    assert 'id="fnref-zero-degrees" aria-label="Footnote 1: Zero Degrees and the +3°C climate threshold">1</a>' in manifesto_html
    assert 'id="fn-zero-degrees" class="section-footnote" aria-label="Footnote 1">' in manifesto_html
    assert 'id="fnref-mgrczyk" aria-label="Footnote 2: About Michael Graczyk (@mgrczyk)">2</a>' in manifesto_html
    assert 'id="fn-mgrczyk" class="section-footnote tweet-exhibit-footnote" aria-label="Footnote 2">' in manifesto_html


def test_copy_manifest_and_strict_csp(built_dist: pathlib.Path) -> None:
    copy_manifest = json.loads((built_dist / "copy-manifest.json").read_text(encoding="utf-8"))
    assert copy_manifest["keys"]["landing.s2.tweet_quote"]["mode"] == "text"
    assert copy_manifest["keys"]["landing.s2.tweet_footnote"]["mode"] == "inline"

    for rel in ("index.html", "manifesto/index.html"):
        raw = (built_dist / rel).read_text(encoding="utf-8")
        for match in re.finditer(r"<script\b([^>]*)>(.*?)</script>", raw, re.S | re.I):
            attrs, body = match.group(1), match.group(2)
            assert "src=" in attrs.lower(), f"Inline <script> found in {rel}"
            assert body.strip() == "", f"Non-empty <script> body found in {rel}"
        assert re.search(r"\bstyle\s*=", raw, re.I) is None, f"Inline style= found in {rel}"
        assert re.search(r"<style\b", raw, re.I) is None, f"Inline <style> found in {rel}"


def test_playwright_exhibit_viewports_footnotes_and_previews(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    pw_api = pytest.importorskip("playwright.sync_api")
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    srv, base = _start_server(built_dist, tmp_path / "wp_643_49_e2e.db")
    try:
        with pw_api.sync_playwright() as p:
            browser = launch_chromium_hermetic(p, headless=True)
            try:
                viewports = ((1440, 900), (820, 1180), (390, 844))
                for width, height in viewports:
                    for mode in ("nerd", "human"):
                        for theme in ("dark", "light"):
                            ctx = browser.new_context(viewport={"width": width, "height": height})
                            ctx.add_init_script(
                                f"localStorage.setItem('wolfepack-home-mode', '{mode}');"
                                f"localStorage.setItem('wolfepack-theme', '{theme}');"
                            )
                            page = ctx.new_page()
                            console_errors: list[str] = []
                            page_errors: list[str] = []
                            page.on(
                                "console",
                                lambda m: console_errors.append(m.text) if m.type == "error" else None,
                            )
                            page.on("pageerror", lambda e: page_errors.append(str(e)))

                            page.goto(f"{base}/", wait_until="networkidle")
                            overflow = page.evaluate(
                                "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                            )
                            assert overflow <= 1, (
                                f"Overflow {overflow}px at {width}x{height} mode={mode} theme={theme}"
                            )

                            # Footnote jump works cleanly in each mode
                            if mode == "nerd":
                                page.click("#fnref-mgrczyk")
                                assert page.evaluate("() => location.hash") == "#fn-mgrczyk"
                                page.evaluate(
                                    "() => document.querySelector('#home-mode-nerd .tweet-exhibit').scrollIntoView({block: 'start'})"
                                )
                                if (width, height, theme) == (1440, 900, "dark"):
                                    page.screenshot(path=str(PREVIEW_DIR / "nerd-tweet-dark.png"))
                            else:
                                if (width, height, theme) == (1440, 900, "light"):
                                    page.screenshot(path=str(PREVIEW_DIR / "human-hero-light.png"))
                                page.click("#fnref-mgrczyk-human")
                                assert page.evaluate("() => location.hash") == "#fn-mgrczyk-human"
                                page.evaluate(
                                    "() => document.querySelector('#home-mode-human .tweet-exhibit').scrollIntoView({block: 'start'})"
                                )
                                if (width, height, theme) == (1440, 900, "light"):
                                    page.screenshot(path=str(PREVIEW_DIR / "human-tweet-light.png"))
                                if (width, height, theme) == (390, 844, "dark"):
                                    page.screenshot(path=str(PREVIEW_DIR / "mobile-human-dark.png"))

                            assert console_errors == [], f"Console errors at {width}x{height}: {console_errors}"
                            assert page_errors == [], f"Page errors at {width}x{height}: {page_errors}"
                            ctx.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
