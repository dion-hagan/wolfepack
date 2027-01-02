"""Tests for the unlisted `/manifesto` plain-human preview draft (`wp-643.45`).

Verifies:
  - `site/build.py` emits `manifesto/index.html` without altering live pages or discovery files.
  - `site/server.py` serves `/manifesto`, `/manifesto/`, and `/manifesto/index.html` with
    HTTP 200 and `X-Robots-Tag: noindex, nofollow`, while leaving other routes untouched.
  - HTML carries `<meta name="robots" content="noindex, nofollow">` and zero nav/footer links.
  - `/manifesto` is absent from `sitemap.xml`, `search-index.json`, `robots.txt`,
    `manifest.json`, and `/` nav & footer.
  - Zero occurrences of banned SWE/AI/hardware jargon across visible text, `<title>`,
    `<meta name="description">`, and social meta tags.
  - Zero links to `/`, `/blog`, `/docs`, `/download`, `/founder`, `/charter`, or `github.com`.
  - Dark & Light theme toggle works smoothly with zero horizontal overflow in Playwright.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import sys
import threading
import urllib.error
import urllib.request
from html.parser import HTMLParser
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"

BANNED_JARGON_TERMS: tuple[str, ...] = (
    "agent",
    "agents",
    "token",
    "tokens",
    "vram",
    "gpu",
    "gpus",
    "rtx",
    "open-weight",
    "cli",
    "git",
    "github",
    "beads",
    "alpha",
    "beta",
    "pup",
    "pups",
    "harness",
    "benchmark",
    "benchmarks",
    "api",
    "sdk",
    "sqlite",
    "quic",
    "localhost",
    "llm",
    "worktree",
    "deploy",
    "repo",
    "codebase",
    "packwire",
    "howl",
    "wolfeden",
    "claude",
    "gemini",
    "codex",
    "openrouter",
    "chatgpt",
    "airbnb",
    "mcp",
    "docker",
    "json",
    "sse",
    "silicon",
    "inference",
    "prompt",
    "prompts",
    "workflow",
    "workflows",
    "multi-agent",
    "terminal",
    "terminals",
    "developer",
    "developers",
    "software engineer",
)

FORBIDDEN_LINK_PREFIXES: tuple[str, ...] = (
    "/blog",
    "/docs",
    "/download",
    "/founder",
    "/charter",
)


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wolfepack_site_build_manifesto", SITE_DIR / "build.py")
site_server = _load_module("wolfepack_site_server_manifesto", SITE_DIR / "server.py")


class _PageInspector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._exhibit_depth = 0
        self._in_title = False
        self.text_chunks: list[str] = []
        self.non_exhibit_text_chunks: list[str] = []
        self.title_chunks: list[str] = []
        self.meta_tags: list[dict[str, str]] = []
        self.links: list[str] = []
        self.canonical_links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        classes = attr_map.get("class", "").split()
        if t in ("script", "style"):
            self._skip_depth += 1
        elif t == "figure" and "tweet-exhibit" in classes:
            self._exhibit_depth += 1
        elif self._exhibit_depth > 0 and t == "figure":
            self._exhibit_depth += 1
        elif t == "title":
            self._in_title = True
        elif t == "meta":
            self.meta_tags.append(attr_map)
        elif t == "a":
            self.links.append(attr_map.get("href", ""))
        elif t == "link" and attr_map.get("rel", "").lower() == "canonical":
            self.canonical_links.append(attr_map.get("href", ""))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "figure" and self._exhibit_depth > 0:
            self._exhibit_depth -= 1
        elif t == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_chunks.append(data)
        self.text_chunks.append(data)
        if self._exhibit_depth == 0:
            self.non_exhibit_text_chunks.append(data)

    @property
    def visible_text(self) -> str:
        return " ".join(self.text_chunks)

    @property
    def non_exhibit_text(self) -> str:
        return " ".join(self.non_exhibit_text_chunks)

    @property
    def title(self) -> str:
        return "".join(self.title_chunks).strip()


def find_jargon_hits(text: str) -> list[str]:
    hits: list[str] = []
    for term in BANNED_JARGON_TERMS:
        pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE)
        if pattern.search(text):
            hits.append(term)
    return hits


@pytest.fixture(scope="module")
def built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wolfepack_manifesto_dist")
    site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=SITE_DIR / "static",
        out_dir=out_dir,
    )
    return out_dir


def _http_get(url: str) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        return err.code, hdrs, err.read()


def test_manifesto_built_and_stealth_excluded_from_discovery(built_dist: pathlib.Path) -> None:
    manifesto_html = built_dist / "manifesto" / "index.html"
    assert manifesto_html.is_file(), "dist/manifesto/index.html was not built"

    for discovery_file in ("sitemap.xml", "search-index.json", "robots.txt", "manifest.json"):
        raw = (built_dist / discovery_file).read_text(encoding="utf-8")
        assert "/manifesto" not in raw, f"/manifesto leaked into {discovery_file}"

    search_index = json.loads((built_dist / "search-index.json").read_text(encoding="utf-8"))
    for entry in search_index["entries"]:
        assert entry.get("route") != "/manifesto"
        assert entry.get("slug") != "manifesto"

    manifest = json.loads((built_dist / "manifest.json").read_text(encoding="utf-8"))
    assert "manifesto" not in manifest["routes"]
    assert "/manifesto" not in manifest["routes"].values()
    for bucket in ("posts", "docs", "concepts"):
        for item in manifest[bucket]:
            assert item.get("route") != "/manifesto"
            assert item.get("slug") != "manifesto"

    for discovery_file in ("sitemap.xml", "robots.txt"):
        raw = (built_dist / discovery_file).read_text(encoding="utf-8")
        assert "manifesto" not in raw.lower(), f"'manifesto' leaked into {discovery_file}"

    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")
    assert "/manifesto" not in landing_html
    assert "manifesto" not in landing_html.lower()

    copy_manifest = json.loads((built_dist / "copy-manifest.json").read_text(encoding="utf-8"))
    assert "manifesto" not in copy_manifest["pages"]


def test_manifesto_meta_and_minimal_stealth_chrome(built_dist: pathlib.Path) -> None:
    raw = (built_dist / "manifesto" / "index.html").read_text(encoding="utf-8")
    parser = _PageInspector()
    parser.feed(raw)

    robots_metas = [
        m.get("content", "").lower()
        for m in parser.meta_tags
        if m.get("name", "").lower() == "robots"
    ]
    assert robots_metas == ["noindex, nofollow"]
    assert parser.canonical_links == [], "Unlisted preview should omit canonical link"

    # Only in-page skip link and Zero Degrees / @mgrczyk footnote anchors allowed; zero links to site pages or GitHub.
    assert parser.links == [
        "#main-content",
        "#fn-zero-degrees",
        "#fnref-zero-degrees",
        "#fn-mgrczyk",
        "#fnref-mgrczyk",
    ]
    for href in parser.links:
        lower = href.lower()
        assert "github.com" not in lower
        for prefix in FORBIDDEN_LINK_PREFIXES:
            assert not lower.startswith(prefix), f"Forbidden link {href!r} on /manifesto"

    # Zero occurrences of the word "manifesto" in visible header or footer text.
    header_match = re.search(r"<header\b[^>]*>(.*?)</header>", raw, re.S | re.I)
    footer_match = re.search(r"<footer\b[^>]*>(.*?)</footer>", raw, re.S | re.I)
    assert header_match is not None and footer_match is not None
    header_text = re.sub(r"<[^>]+>", " ", header_match.group(1))
    footer_text = re.sub(r"<[^>]+>", " ", footer_match.group(1))
    assert "manifesto" not in header_text.lower()
    assert "manifesto" not in footer_text.lower()

    # Zero external CDN references.
    assert not re.search(
        r"https?://(?:fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com)",
        raw,
        re.I,
    )
    # Zero hardcoded PT/PST/PDT timestamps.
    assert not re.search(r"\b(?:PST|PDT|PT)\b", parser.visible_text)


def test_manifesto_zero_banned_jargon(built_dist: pathlib.Path) -> None:
    raw = (built_dist / "manifesto" / "index.html").read_text(encoding="utf-8")
    parser = _PageInspector()
    parser.feed(raw)

    meta_descriptions = [
        m.get("content", "")
        for m in parser.meta_tags
        if m.get("name", "").lower() == "description"
        or m.get("property", "").lower() in ("og:title", "og:description")
        or m.get("name", "").lower() in ("twitter:title", "twitter:description")
    ]
    assert meta_descriptions, "Expected description/social meta tags"

    combined_text = "\n".join([parser.title, *meta_descriptions, parser.visible_text])
    non_exhibit_combined = "\n".join([parser.title, *meta_descriptions, parser.non_exhibit_text])

    # "Claude" is allowed strictly inside the verbatim .tweet-exhibit primary-source quote.
    exhibit_only_terms = {"claude"}
    full_page_hits = [t for t in find_jargon_hits(combined_text) if t not in exhibit_only_terms]
    outside_exhibit_hits = [t for t in find_jargon_hits(non_exhibit_combined) if t in exhibit_only_terms]
    assert full_page_hits == [], f"Banned jargon found on /manifesto: {full_page_hits}"
    assert outside_exhibit_hits == [], (
        f"Quote-only terms leaked outside .tweet-exhibit on /manifesto: {outside_exhibit_hits}"
    )

    # Confirm CEO-approved plain-human terms (wp-643.51) are clearly present.
    for required_term in ("AI", "OpenAI", "Anthropic", "Google", "future of work"):
        assert required_term in combined_text, f"Missing expected plain-human term {required_term!r}"

    # Confirm Human-to-Human wording replaced plain-language (wp-643.54).
    assert "Human-to-Human" in combined_text
    assert "human-to-human" in combined_text
    assert re.search(r"plain[- ]language", combined_text, re.I) is None, (
        "Stale 'plain language' / 'plain-language' wording remains on /manifesto"
    )


def test_manifesto_server_x_robots_header(built_dist: pathlib.Path, tmp_path: pathlib.Path) -> None:
    srv = site_server.create_server(
        dist_dir=built_dist,
        db_path=tmp_path / "waitlist.db",
        host="127.0.0.1",
        port=0,
    )
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        for route in ("/manifesto", "/manifesto/", "/manifesto/index.html"):
            status, headers, body = _http_get(f"{base}{route}")
            assert status == 200, f"{route} returned {status}"
            assert headers.get("x-robots-tag") == "noindex, nofollow", f"{route} missing X-Robots-Tag"
            assert b"Don\xe2\x80\x99t Hand the Future of Work to Three AI Companies." in body

        # Confirm other routes are untouched (no X-Robots-Tag added to /).
        status, headers, _ = _http_get(f"{base}/")
        assert status == 200
        assert "x-robots-tag" not in headers
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)


def test_manifesto_playwright_theme_toggle_and_zero_overflow(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    playwright = pytest.importorskip("playwright.sync_api")

    srv = site_server.create_server(
        dist_dir=built_dist,
        db_path=tmp_path / "waitlist.db",
        host="127.0.0.1",
        port=0,
    )
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch()
            for width, height in ((390, 844), (820, 1180), (1440, 900)):
                context = browser.new_context(viewport={"width": width, "height": height})
                page = context.new_page()
                console_errors: list[str] = []
                page_errors: list[str] = []
                page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                page.goto(f"{base}/manifesto", wait_until="networkidle")
                assert page.locator("html").get_attribute("data-theme") == "dark"
                overflow_dark = page.evaluate(
                    "() => document.documentElement.scrollWidth <= window.innerWidth"
                )
                assert overflow_dark, f"Horizontal overflow in dark mode at {width}x{height}"

                # Touch target >= 44px on the theme toggle.
                toggle = page.locator("[data-theme-toggle]")
                box = toggle.bounding_box()
                assert box is not None and box["height"] >= 44 and box["width"] >= 44

                toggle.click()
                assert page.locator("html").get_attribute("data-theme") == "light"
                overflow_light = page.evaluate(
                    "() => document.documentElement.scrollWidth <= window.innerWidth"
                )
                assert overflow_light, f"Horizontal overflow in light mode at {width}x{height}"

                assert console_errors == [], f"Console errors at {width}x{height}: {console_errors}"
                assert page_errors == [], f"Page errors at {width}x{height}: {page_errors}"
                context.close()
            browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=2)
