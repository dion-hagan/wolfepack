"""Hermetic unit, integration, and Playwright E2E tests for WolfePack public site (`wp-643.1`/`wp-643.3`/`wp-643.4`).

Covers:
  - `site/build.py`: cataloging 15 blog posts + 9 docs + 42 assets, manifest schema,
    0 missing assets, 0 broken internal links, 0 GitHub repo / raw URL leaks, 0 external CDN assets.
  - Landing hero card (`wp-643.4`): `a.hero-frame-link` resolves Post 10 dynamically (with a
    canonical title/route fallback), wraps `figure.hero-frame`, nests zero interactive elements,
    and navigates to the Post 10 article on click across all viewports.
  - `/founder` origin story page (`wp-643.3`): route published in the manifest, landing-page
    Founder teaser band ordered before `#early-access`, and the page's Airbnb Production
    Infrastructure -> ADLC narrative, 5-row comparison table, 3-pillar creed, and the single
    external Forbes link (`target="_blank"` + `rel="noopener noreferrer"`).
  - `site/server.py`: `/healthz`, gzip + Cache-Control + security headers, static routes,
    path traversal protection, `POST /api/waitlist` (validation, normalization, duplicate,
    honeypot, per-IP X-Forwarded-For rate limiting, structured JSON stdout log, non-blocking
    webhook forwarder), `GET /api/waitlist/export` (503 unset, 401 bad token, 200 JSON + CSV).
  - `site/Dockerfile` and `site/do-app.yaml` structural sanity (basic-xxs, /healthz, 8080,
    no committed secrets).
  - Playwright Chromium E2E across Dark + Light themes and Desktop + iPad + Mobile viewports
    with 0 console errors, 0 pageerrors, 0 failed asset loads, theme persistence, live
    waitlist submission, and the landing teaser -> `/founder` navigation path.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import hmac
import http.client
import importlib.util
import io
import json
import pathlib
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wolfepack_site_build", SITE_DIR / "build.py")
site_server = _load_module("wolfepack_site_server", SITE_DIR / "server.py")


FORBIDDEN_GITHUB_RE = re.compile(
    r"raw\.githubusercontent\.com|github\.com/dion-hagan/(?!wolfepack(?:/|$|[?#\"'\s<>\)\]]))",
    re.IGNORECASE,
)
EXTERNAL_CDN_RE = re.compile(
    r"https?://(?:fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com)",
    re.IGNORECASE,
)

POST_13_SLUG = "owning-your-own-engine-local-ai-cloud-freedom-and-pack-stride"
POST_13_ROUTE = f"/blog/{POST_13_SLUG}"
POST_13_PUBLISHED_DATE = "2026-12-20"
POST_14_SLUG = "benchmarked-in-an-afternoon-local-model-upgrades-in-wolfeden"
POST_14_ROUTE = f"/blog/{POST_14_SLUG}"
POST_14_PUBLISHED_DATE = "2026-12-21"
POST_15_SLUG = "measuring-the-whole-machine-a-three-layer-verification-suite"
POST_15_ROUTE = f"/blog/{POST_15_SLUG}"
POST_15_PUBLISHED_DATE = "2026-12-21"
POST_10_SLUG = "leading-the-pack-why-multi-agent-ai-needs-a-command-post-not-another-chat-box"
POST_10_ROUTE = f"/blog/{POST_10_SLUG}"
POST_10_TITLE = "Leading the Pack: Why Multi-Agent AI Needs a Command Post, Not Another Chat Box"
FOUNDER_ROUTE = "/founder"
# Derive expected catalog counts from docs/wiki so parallel blog posts stay green.
EXPECTED_POST_COUNT = len(
    re.findall(r"^###\s+\d+\s+·\s+\[", (WIKI_DIR / "Blog.md").read_text(encoding="utf-8"), re.M)
)
EXPECTED_ASSET_COUNT = sum(1 for p in (WIKI_DIR / "assets").iterdir() if p.is_file())
assert EXPECTED_POST_COUNT >= 15
assert EXPECTED_ASSET_COUNT >= 42
# The only external <a href> allowed on /founder.
FORBES_FOUNDER_ARTICLE_URL = (
    "https://www.forbes.com/councils/forbestechcouncil/2026/12/10/"
    "the-agent-development-lifecycle-is-the-new-cicd/"
)
# External citation / repo links permitted on the v2 editorial landing page (/).
LANDING_CITATION_URLS = (
    "https://morleymedia.dev",
    "https://grahammorley.dev",
    "https://github.com/dion-hagan/wolfepack",
)


@pytest.fixture(scope="module")
def built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wolfepack_site_dist")
    result = site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=SITE_DIR / "static",
        out_dir=out_dir,
    )
    assert len(result.posts) == EXPECTED_POST_COUNT
    assert len(result.docs) == 11
    assert len(result.concepts) == 20
    assert len(result.assets) == EXPECTED_ASSET_COUNT
    return out_dir


def _start_server(
    dist_dir: pathlib.Path,
    db_path: pathlib.Path,
    *,
    admin_token: str = "",
    webhook_url: str = "",
    github_webhook_secret: str = "",
    ticker_max_sse_clients: int = 64,
    ticker_keepalive_s: float = 25.0,
    rate_limit_max: int = 5,
    rate_limit_window_s: float = 60.0,
    trust_proxy_headers: bool = True,
) -> tuple[Any, str, io.StringIO]:
    log_buf = io.StringIO()
    srv = site_server.create_server(
        dist_dir=dist_dir,
        db_path=db_path,
        host="127.0.0.1",
        port=0,
        admin_token=admin_token,
        webhook_url=webhook_url,
        github_webhook_secret=github_webhook_secret,
        ticker_max_sse_clients=ticker_max_sse_clients,
        ticker_keepalive_s=ticker_keepalive_s,
        rate_limit_max=rate_limit_max,
        rate_limit_window_s=rate_limit_window_s,
        trust_proxy_headers=trust_proxy_headers,
        log_stream=log_buf,
    )
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    port = srv.server_address[1]
    return srv, f"http://127.0.0.1:{port}", log_buf


def _sign_github_payload(secret: str, raw_body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def _read_sse_chunk_until(resp: http.client.HTTPResponse, marker: bytes, *, timeout_s: float = 3.0) -> bytes:
    deadline = time.monotonic() + timeout_s
    buf = bytearray()
    while time.monotonic() < deadline:
        line = resp.readline()
        if not line:
            break
        buf.extend(line)
        if marker in buf:
            break
    return bytes(buf)


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        return err.code, hdrs, err.read()


# ---------------------------------------------------------------------------
# 1. Build pipeline & leak / asset verification
# ---------------------------------------------------------------------------


def test_build_pipeline_catalog_assets_and_zero_leaks(built_dist: pathlib.Path) -> None:
    manifest_path = built_dist / "manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert manifest["counts"]["posts"] == EXPECTED_POST_COUNT
    assert manifest["counts"]["docs"] == 11
    assert manifest["counts"]["concepts"] == 20
    assert manifest["counts"]["assets"] == EXPECTED_ASSET_COUNT
    assert len(manifest["posts"]) == EXPECTED_POST_COUNT
    assert len(manifest["docs"]) == 11
    assert len(manifest["concepts"]) == 20
    assert len(manifest["assets"]) == EXPECTED_ASSET_COUNT

    # /founder and /docs/concepts are first-class published routes in the manifest
    assert manifest["routes"]["founder"] == FOUNDER_ROUTE
    assert manifest["routes"]["concepts"] == "/docs/concepts"
    assert (built_dist / "founder" / "index.html").is_file()
    assert (built_dist / "docs" / "concepts" / "index.html").is_file()

    # Every wiki asset must be copied to dist/assets/
    wiki_assets = sorted(p.name for p in (WIKI_DIR / "assets").iterdir() if p.is_file())
    dist_assets = sorted(p.name for p in (built_dist / "assets").iterdir() if p.is_file())
    assert dist_assets == wiki_assets

    # Every post must have slug, title, summary, reading_time, hero_image, and generated HTML
    for post in manifest["posts"]:
        assert post["slug"]
        assert post["title"]
        assert post["summary"]
        assert post["reading_time"]
        assert post["hero_image"].startswith("/assets/")
        assert (built_dist / post["hero_image"].lstrip("/")).is_file()
        assert (built_dist / "blog" / post["slug"] / "index.html").is_file()

    # Post 13 (the founder-story companion post) is cataloged with its metadata
    post_13 = next((p for p in manifest["posts"] if p["number"] == "13"), None)
    assert post_13 is not None, "Post 13 missing from the compiled manifest"
    assert post_13["slug"] == POST_13_SLUG
    assert post_13["route"] == POST_13_ROUTE
    assert post_13["published_date"] == POST_13_PUBLISHED_DATE

    # Post 14 (Mistral 5 Nano vs Qwen4 local model-upgrade case study, wp-643.7)
    post_14 = next((p for p in manifest["posts"] if p["number"] == "14"), None)
    assert post_14 is not None, "Post 14 missing from the compiled manifest"
    assert post_14["slug"] == POST_14_SLUG
    assert post_14["route"] == POST_14_ROUTE
    assert post_14["published_date"] == POST_14_PUBLISHED_DATE
    assert post_14["hero_image"] == "/assets/blog-14-hero.jpg"
    assert post_14["diagram_image"] == "/assets/blog-14-diagram.svg"

    # Post 15 (3-Layer Verification Suite engineering story, wp-3mo)
    post_15 = next((p for p in manifest["posts"] if p["number"] == "15"), None)
    assert post_15 is not None, "Post 15 missing from the compiled manifest"
    assert post_15["slug"] == POST_15_SLUG
    assert post_15["route"] == POST_15_ROUTE
    assert post_15["published_date"] == POST_15_PUBLISHED_DATE
    assert post_15["hero_image"] == "/assets/blog-15-hero.jpg"
    assert post_15["diagram_image"] == "/assets/blog-15-diagram.svg"

    # Every doc must have slug, title, group, and generated HTML
    for doc in manifest["docs"]:
        assert doc["slug"]
        assert doc["title"]
        assert doc["group"]
        assert (built_dist / "docs" / doc["slug"] / "index.html").is_file()

    # Zero GitHub repo/raw URLs and zero external CDN assets across ALL generated text files
    text_exts = {".html", ".css", ".js", ".json", ".svg"}
    for path in built_dist.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in text_exts:
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(built_dist).as_posix()
        assert not FORBIDDEN_GITHUB_RE.search(content), f"GitHub repo/raw leak in {rel}"
        assert not EXTERNAL_CDN_RE.search(content), f"External CDN URL in {rel}"

    # Verify required landing page narrative & verified benchmarks, and no pricing tiers
    index_html = (built_dist / "index.html").read_text(encoding="utf-8")
    for required in (
        "Early Access",
        "96.2%",
        "99.75%",
        "$231.53",
        "70ms",
        "100&times; faster",
        "0s",
        "7.4s",
        "RTX",
        "5090",
        "Mac Studio",
        "Tier-3",
        "Den Lead",
        "Beads",
        "/api/waitlist",
    ):
        assert required in index_html, f"Missing expected landing page content: {required!r}"
    assert "$/mo" not in index_html
    assert "Pricing Tiers" not in index_html

    # Landing page v2 Reading Index includes the /founder link inside #early-access
    assert 'class="reading-index"' in index_html
    assert 'href="/founder"' in index_html
    early_access_start = index_html.index('id="early-access"')
    early_access_end = index_html.index("</section>", early_access_start)
    early_access_section = index_html[early_access_start:early_access_end]
    assert 'class="reading-row" href="/founder"' in early_access_section, (
        "Reading Index inside #early-access must link to /founder"
    )

    # /founder origin-story page content & locally vendored Hugo portrait
    assert (built_dist / "static" / "founder-dion.jpg").is_file()
    founder_html = (built_dist / "founder" / "index.html").read_text(encoding="utf-8")
    for required in (
        "Dion Hagan",
        "Hi, I&rsquo;m <strong>Dion Hagan</strong>",
        "Computer Science at Harvard",
        "Harvard CS",
        "Founder, WolfePack &middot; Harvard CS &middot; Ex-Airbnb CI/CD &amp; DLC",
        "Why I&rsquo;m Evolving the <em>Agent Development Lifecycle</em>",
        "taught me one",
        "When I spearheaded the",
        "Microservices I migrated onto Spinnaker pipelines",
        "Three Pillars I Carried Over From Production Infrastructure",
        "Airbnb Production Infrastructure",
        "Spinnaker",
        "CI/CD",
        "ADLC",
        "The Inflection Point: Early AI Tooling at Scale",
        "spinnaker-mcp",
        "Meet Hugo &mdash; my dog and the muse behind WolfePack.",
        "Confidence Over Babysitting",
        "Lego blocks",
        "solo developers",
        "Hybrid <strong>free local compute</strong> (any VRAM or unified RAM you have)",
        POST_13_ROUTE,
        'href="/#early-access"',
    ):
        assert required in founder_html, f"Missing expected /founder content: {required!r}"
    assert "(RTX 5090 / Mac Studio)" not in founder_html
    # First-person voice audit: zero third-person bio phrasing inside <main>
    main_match = re.search(r"<main[^>]*>(.*?)</main>", founder_html, re.DOTALL | re.IGNORECASE)
    assert main_match is not None, "/founder must wrap content in <main>"
    main_html = main_match.group(1)
    for forbidden_bio in (
        "Dion Hagan's",
        "Dion Hagan&rsquo;s",
        "Dion's",
        "Dion&rsquo;s",
        "Dion Hagan on",
        "taught <strong>Dion Hagan</strong>",
        "the founder",
    ):
        assert forbidden_bio.lower() not in main_html.lower(), (
            f"Unexpected third-person /founder phrase: {forbidden_bio!r}"
        )
    main_text = re.sub(r"<[^>]+>", " ", main_html)
    third_person_pronouns = re.findall(r"\b(?:he|his|him)\b", main_text, re.IGNORECASE)
    assert not third_person_pronouns, (
        f"Unexpected third-person pronouns in /founder <main>: {third_person_pronouns}"
    )
    assert re.search(
        r'<img[^>]+src="/static/founder-dion\.jpg\?v=[0-9a-f]{12}"',
        founder_html,
    ), "/founder must render locally vendored /static/founder-dion.jpg?v=<12-hex>"
    assert "avatars.githubusercontent.com" not in founder_html
    assert not FORBIDDEN_GITHUB_RE.search(founder_html)
    assert 'href="https://github.com/dion-hagan/wolfepack"' in founder_html
    assert "$0" not in founder_html, "Founder page must not use '$0' phrasing for local compute"
    assert re.search(r"\bstyle\s*=", founder_html, re.IGNORECASE) is None, (
        "/founder must contain zero inline style= attributes"
    )
    assert 'class="founder-comparison-table"' in founder_html
    assert founder_html.count('class="creed-card"') == 3
    assert 'class="further-reading-card"' in founder_html

    # search-index.json /founder entry enriched with Dion Hagan, Hugo, spinnaker-mcp
    search_index = json.loads((built_dist / "search-index.json").read_text(encoding="utf-8"))
    founder_idx = next(e for e in search_index["entries"] if e["route"] == FOUNDER_ROUTE)
    founder_idx_blob = json.dumps(founder_idx, ensure_ascii=False)
    for term in ("Dion Hagan", "Harvard", "Computer Science at Harvard", "Hugo", "spinnaker-mcp", "Airbnb", "WolfePack"):
        assert term in founder_idx_blob, f"Missing {term!r} in search-index.json /founder entry"
    assert "Dion Hagan's" not in founder_idx_blob
    assert "Hi, I'm Dion Hagan" in founder_idx["summary"]
    assert "Computer Science at Harvard" in founder_idx["summary"]
    assert "my eight years" in founder_idx["summary"]
    assert "I studied Computer Science at Harvard" in founder_idx["body"]
    assert "I spent eight years" not in founder_idx["body"]

    # The single external Forbes link opens safely in a new tab
    forbes_at = founder_html.index(FORBES_FOUNDER_ARTICLE_URL)
    forbes_tag = founder_html[
        founder_html.rindex("<a ", 0, forbes_at) : founder_html.index(">", forbes_at)
    ]
    assert 'target="_blank"' in forbes_tag, f"Forbes link must open in a new tab: {forbes_tag}"
    assert 'rel="noopener noreferrer"' in forbes_tag, (
        f'Forbes link must carry rel="noopener noreferrer": {forbes_tag}'
    )


class _AnchorListParser(HTMLParser):
    """Capture anchor tags (href, class, target, rel, text) from rendered HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[dict[str, str]] = []
        self._current: dict[str, str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            attrs_map = dict(attrs)
            self._current = {
                "href": attrs_map.get("href") or "",
                "class": attrs_map.get("class") or "",
                "target": attrs_map.get("target") or "",
                "rel": attrs_map.get("rel") or "",
                "text": "",
            }

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._current is not None:
            self.anchors.append(self._current)
            self._current = None

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._current["text"] += data


def _extract_anchors(html_text: str) -> list[dict[str, str]]:
    parser = _AnchorListParser()
    parser.feed(html_text)
    parser.close()
    return parser.anchors


def _extract_archive_band(html_text: str) -> str:
    start = html_text.index('aria-label="Featured stories and documentation"')
    end = html_text.index("</section>", start)
    return html_text[start:end]


def _extract_featured_stories_ledger(html_text: str) -> list[dict[str, str]]:
    band = _extract_archive_band(html_text)
    stories_start = band.index("Featured Engineering Stories")
    docs_start = band.index("Field Guide &amp; Architecture Docs")
    return [
        a
        for a in _extract_anchors(band[stories_start:docs_start])
        if "archive-row" in a["class"].split()
    ]


def test_landing_hero_card_links_to_post_10_and_fallback(built_dist: pathlib.Path) -> None:
    # 1. Built landing page: v2 de-pilled Reading Index links to /blog, /docs, /founder,
    #    and Featured Engineering Stories includes Post 10 carrying its title.
    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")
    assert "hero-frame-link" not in landing_html, "Legacy SaaS hero-frame-link must be removed in v2"

    reading_rows = [
        a for a in _extract_anchors(landing_html) if "reading-row" in a["class"].split()
    ]
    assert [a["href"] for a in reading_rows] == ["/blog", "/docs", "/founder"]

    story_rows = _extract_featured_stories_ledger(landing_html)
    p10_rows = [a for a in story_rows if a["href"] == POST_10_ROUTE]
    assert len(p10_rows) == 1, f"Expected Post 10 in v2 Featured Engineering Stories, got {story_rows}"
    assert POST_10_TITLE in p10_rows[0]["text"]

    # 2. Dynamic resolution: a catalog Post 10 with a distinct title/route wins.
    custom_p10 = site_build.BlogPost(
        number="10",
        slug="custom-hero-ten",
        route="/blog/custom-hero-ten",
        title="Custom Hero Ten Title",
        section="Engineering Stories",
        category="Engineering",
        reading_time="5 min read",
        summary="Custom summary for the hero resolution test.",
        hero_image="/assets/blog-index-hero.jpg",
        diagram_image="",
        source_file="Custom-Hero-Ten.md",
    )
    custom_rows = _extract_featured_stories_ledger(
        site_build._render_landing_page([custom_p10], [])
    )
    assert len(custom_rows) == 1
    assert custom_rows[0]["href"] == "/blog/custom-hero-ten"
    assert "Custom Hero Ten Title" in custom_rows[0]["text"]

    # 3. Fallback: missing Post 10 still renders cleanly with Reading Index intact.
    non_10_post = site_build.BlogPost(
        number="13",
        slug="some-other-post",
        route="/blog/some-other-post",
        title="Some Other Post",
        section="Engineering Stories",
        category="Engineering",
        reading_time="5 min read",
        summary="Another summary.",
        hero_image="/assets/blog-index-hero.jpg",
        diagram_image="",
        source_file="Some-Other-Post.md",
    )
    empty_html = site_build._render_landing_page([], [])
    assert _extract_featured_stories_ledger(empty_html) == []
    assert [
        a["href"] for a in _extract_anchors(empty_html) if "reading-row" in a["class"].split()
    ] == ["/blog", "/docs", "/founder"]

    non_10_html = site_build._render_landing_page([non_10_post], [])
    non_10_rows = _extract_featured_stories_ledger(non_10_html)
    assert len(non_10_rows) == 1
    assert non_10_rows[0]["href"] == "/blog/some-other-post"
    assert "Some Other Post" in non_10_rows[0]["text"]


def test_landing_featured_stories_leads_with_post_13(built_dist: pathlib.Path) -> None:
    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")
    band = _extract_archive_band(landing_html)
    assert 'class="ed-archive-band"' in landing_html
    assert 'Featured Engineering Stories' in band
    rows = _extract_featured_stories_ledger(landing_html)
    assert len(rows) == 6, f"expected 6 Featured Engineering Stories rows, got {len(rows)}"
    assert rows[0]["href"] == POST_13_ROUTE, "Post 13 must lead the Featured Engineering Stories ledger"
    assert "Owning Your Own Engine" in rows[0]["text"]
    assert "13 ·" in rows[0]["text"]


def test_v2_editorial_landing_copy_anchors_and_depilled_contract(
    built_dist: pathlib.Path,
) -> None:
    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")

    # CEO-locked Section 7 phrasing & hero/pullquote integrity
    assert "ex-industry builders, indie hackers, and local pioneers" in landing_html
    for forbidden in ("staff engineers", "local-GPU builders", "solo founders"):
        assert re.search(re.escape(forbidden), landing_html, re.IGNORECASE) is None, (
            f"Forbidden legacy phrase found on /: {forbidden!r}"
        )
    assert "independent builders" in landing_html
    assert "Sovereign Agent OS" in landing_html

    # Strict de-pilled / CSP contract: zero inline style= attributes, zero external CDNs
    assert re.search(r"\bstyle\s*=", landing_html, re.IGNORECASE) is None, (
        "Landing page must contain zero inline style= attributes"
    )
    assert not EXTERNAL_CDN_RE.search(landing_html)
    for m in re.finditer(r"<(?:link|script)\b[^>]+>", landing_html, re.IGNORECASE):
        tag = m.group(0)
        if re.search(r'\b(?:href|src)="https?://', tag, re.IGNORECASE):
            assert "https://wolfepack.dev" in tag, f"External <link>/<script> tag on /: {tag}"

    # Required DOM anchors & interactive hooks
    for hook in (
        'id="benchmarks"',
        'id="architecture"',
        'id="early-access"',
        'id="waitlist-form"',
        'id="wl-email"',
        'id="wl-role"',
        'id="wl-stack"',
        'id="wl-website"',
        'id="waitlist-status"',
        "data-theme-toggle",
        "data-nav-toggle",
    ):
        assert hook in landing_html, f"Missing required v2 landing hook/anchor: {hook}"

    # Content-hash cache-busting (?v=<12-char hex>) on styles.css and app.js
    assert re.search(r'href="/static/styles\.css\?v=[0-9a-f]{12}"', landing_html), (
        "styles.css must include a 12-char hex ?v= content hash"
    )
    assert re.search(r'src="/static/app\.js\?v=[0-9a-f]{12}"', landing_html), (
        "app.js must include a 12-char hex ?v= content hash"
    )

    # wp-643.33 / wp-643.38: hardware-inclusive Runs On strip without '$0' phrasing
    assert "Whaddya got? (free local &middot; any VRAM, any RAM)" in landing_html
    assert "$0 Local RTX 5090 / Mac Studio" not in landing_html
    assert "$0" not in landing_html, "Landing page must not use '$0' or '$0.00' phrasing for local compute"
    assert "$0.00" not in landing_html
    assert "63 RTX 5090 runs" in landing_html
    assert "ex-industry builders, indie hackers, and local pioneers" in landing_html

    # wp-643.35: zero occurrences of "manifesto" on / and in nav/footer across all pages
    assert "manifesto" not in landing_html.lower(), (
        "Landing page must contain zero occurrences of 'manifesto'"
    )
    for html_file in built_dist.rglob("*.html"):
        page_text = html_file.read_text(encoding="utf-8")
        if '<header class="site-header"' in page_text:
            header_chunk = page_text[
                page_text.index('<header class="site-header"') : page_text.index("</header>")
            ]
            assert "manifesto" not in header_chunk.lower(), (
                f"Header nav still contains 'manifesto' in {html_file}"
            )
        if '<footer class="site-footer"' in page_text:
            footer_chunk = page_text[
                page_text.index('<footer class="site-footer"') : page_text.index("</footer>")
            ]
            assert "manifesto" not in footer_chunk.lower(), (
                f"Footer nav still contains 'manifesto' in {html_file}"
            )

    # wp-643.52: sober climate-change framing + 'AI Is Here.' hero headline (with dotted Runtime tooltip)
    assert re.search(
        r'<h1>AI Is Here\. <em>Own the <button[^>]*class="term"[^>]*data-term="Runtime"[^>]*>Runtime</button>\.</em> Build on Your Own Iron\.</h1>',
        landing_html,
    ), "Landing hero H1 must render 'AI Is Here. Own the Runtime. Build on Your Own Iron.' with Runtime .term tooltip"
    assert "ai is power" not in landing_html.lower(), (
        "Old 'AI Is Power' phrase must no longer appear on /"
    )
    assert "Like climate change, AI" in landing_html, (
        "Landing hero deck must carry the sober climate-change framing"
    )
    assert "on hardware nobody can revoke." in landing_html
    for term_label in ("Frontier cloud", "token", "open-weight", "sovereign"):
        assert re.search(
            rf'<button[^>]*class="term"[^>]*>{re.escape(term_label)}</button>',
            landing_html,
        ), f"Missing interactive .term tooltip for {term_label!r} in hero.deck"
    for soft_phrase in (
        "Calm Home Office for AI Helpers",
        "Use AI on Your Terms",
    ):
        assert soft_phrase not in landing_html, (
            f"Soft brochure phrasing must not appear on /: {soft_phrase!r}"
        )

    # wp-643.36: What / Why / How arc + restored sharp 20f18ac editorial headlines + Electricity Question
    for required_copy in (
        "01 // What WolfePack Is",
        "Local Silicon, Deterministic Rails, and Software You Actually Own",
        "02 // Why Local-First Matters",
        "AI Is a Weapon as Much as a Tool",
        "03 // How WolfePack Works",
        "Four Principles That Cut Through the Frontier-Cloud Spell",
        "Escape the Sandbox",
        "Local Inference Wins Whenever Control Matters",
        "Own the Runtime, Rent the Model",
        "Typing Gets Free",
        "04 // From Local Harness to Agent OS",
        "A Single Harness Is Step One. Running a Real Operation Takes an <em>Agent OS</em>.",
        "05 // Updated Architecture &amp; Beta Nuances",
        "06 // Proof Over Hype",
        "07 // Join the Sovereign Builder Community",
        "Kindred Reading",
        "Would you still pay a utility company for electricity if you had solar panels, batteries, and a generator sitting in your garage?",
        "Run everyday work on your own power",
        "Rent the grid for heavy surges",
        "Never let three utilities outlaw home solar",
        "Which Best Describes You?",
    ):
        assert required_copy in landing_html, f"Missing expected / copy: {required_copy!r}"

    # wp-643.38: uniform arrow markers on all 9 Home toc-rail items
    toc_rail_m = re.search(r'<aside class="toc-rail" aria-label="On this page">(.*?)</aside>', landing_html, re.S)
    assert toc_rail_m is not None, "Missing .toc-rail on /"
    toc_markers = re.findall(r'<span class="toc-num"[^>]*>(.*?)</span>', toc_rail_m.group(1), re.S)
    assert len(toc_markers) == 9, f"Expected 9 toc-rail items, got {len(toc_markers)}"
    assert all(m.strip() == "&rarr;" for m in toc_markers), (
        f"All 9 toc-rail items must use '&rarr;' markers, got {toc_markers}"
    )

    # wp-643.38: "What Comes Packaged" short list inside #s1 with all 6 bundled pieces
    s1_start = landing_html.index('id="s1"')
    s2_start = landing_html.index('id="s2"')
    s1_html = landing_html[s1_start:s2_start]
    assert "What Comes Packaged" in s1_html
    for packaged_item in (
        "WolfeDen Command Post",
        "Multi-Provider Harness",
        "Local-First Model Routing &amp; Frontier Failover",
        "Beads Task DAG &amp; Zero-Wake Initiative Channels",
        "Skills, Standing Rules &amp; 4-Zone Plugin System",
        "Project Packs &amp; Cross-Project Bridge",
    ):
        assert packaged_item in s1_html, f"Missing packaged item under #s1: {packaged_item!r}"

    # wp-643.38: #s3 narrative glue with Self-Improvement, Open-Source Repo & 4-Zone Plugin System
    s3_start = landing_html.index('id="s3"')
    arch_start = landing_html.index('id="architecture"')
    s3_html = landing_html[s3_start:arch_start]
    for s3_phrase in (
        "Self-Improvement",
        "/retro",
        "https://github.com/dion-hagan/wolfepack",
        "4-Zone Plugin System",
        "without forking core",
    ):
        assert s3_phrase in s3_html, f"Missing #s3 narrative glue phrase: {s3_phrase!r}"

    # wp-643.35 + wp-643.36 + wp-643.37 + wp-643.38: dotted-amber .term tooltips & dedicated concept targets
    assert '<div id="termTooltip" class="term-popover" role="tooltip" aria-hidden="true"></div>' in landing_html
    expected_term_targets = {
        "Runtime": "/docs/concepts/agent-os-runtime",
        "sovereignty": "/docs/concepts/agent-os-runtime",
        "frontier cloud": "/docs/concepts/frontier-cloud-tokens",
        "open-weight": "/docs/concepts/local-silicon-open-weight",
        "tokens": "/docs/concepts/frontier-cloud-tokens",
        "harness": "/docs/concepts/agent-os-runtime",
        "Agent OS": "/docs/concepts/agent-os-runtime",
        "local silicon": "/docs/concepts/local-silicon-open-weight",
        "decentralized federation": "/docs/concepts/decentralized-federation",
        "idle compute": "/docs/concepts/decentralized-federation",
    }
    term_pairs = re.findall(
        r'<button[^>]*class="term"[^>]*data-term="([^"]+)"[^>]*data-href="([^"]+)"',
        landing_html,
    )
    found_terms = {t for t, _ in term_pairs}
    for term, expected_href in expected_term_targets.items():
        assert term in found_terms, f"Missing .term tooltip button for {term!r}"
        actual_hrefs = {h for t, h in term_pairs if t == term}
        assert actual_hrefs == {expected_href}, (
            f".term {term!r} expected data-href={expected_href!r}, got {actual_hrefs}"
        )
    for _term, term_href in term_pairs:
        target_file = built_dist / term_href.lstrip("/") / "index.html"
        assert target_file.is_file(), f"Broken .term data-href target: {term_href}"

    # wp-643.35: interactive #user-stories tabs (4 accessible tabs + 4 panels)
    assert 'id="user-stories"' in landing_html
    assert 'role="tablist"' in landing_html
    story_tabs = re.findall(r'<button[^>]*role="tab"[^>]*id="([^"]+)"', landing_html)
    story_panels = re.findall(r'<div[^>]*role="tabpanel"[^>]*id="([^"]+)"', landing_html)
    assert len(story_tabs) == 4, f"Expected 4 user-story tabs, got {story_tabs}"
    assert len(story_panels) == 4, f"Expected 4 user-story panels, got {story_panels}"
    for persona_copy in (
        "Never used AI",
        "Dabbled with ChatGPT or Claude",
        "Running a simple agent setup",
        "Building my own AI harness",
        "Where you are today",
        "What you can do with WolfePack",
        "Your first 5 minutes",
    ):
        assert persona_copy in landing_html, f"Missing user-story copy: {persona_copy!r}"

    for old_framing in (
        "Synthesizing Graham",
        "Who Graham Morley Is",
        "The Four Truths He Nails",
        "Taking Graham",
        "Graham&rsquo;s essays nail",
    ):
        assert old_framing not in landing_html, f"Old Graham framing remained on /: {old_framing!r}"
    gutters = re.findall(r'<div class="index-gutter">.*?</div>', landing_html, flags=re.S)
    assert len(gutters) == 4
    gutter_labels = [
        re.search(r'<span class="index-src">(.*?)</span>', g, flags=re.S).group(1).strip()
        for g in gutters
    ]
    assert gutter_labels == ["Environment", "Economics", "Governance", "Craft"]

    # External citations morleymedia.dev & grahammorley.dev present with rel="noopener noreferrer"
    anchors = _extract_anchors(landing_html)
    for citation_url in LANDING_CITATION_URLS:
        matches = [a for a in anchors if a["href"] == citation_url]
        assert matches, f"Missing required citation link on /: {citation_url}"
        for match in matches:
            assert set(match["rel"].split()) == {"noopener", "noreferrer"}, (
                f'Citation link missing rel="noopener noreferrer": {match}'
            )
            assert match["target"] == "_blank", f"Citation link should open in new tab: {match}"


def test_landing_federation_populist_datacenter_section(
    built_dist: pathlib.Path,
) -> None:
    """Verify wp-643.37 Decentralized Federation / Populist Data Center section, roadmap honesty & CSS."""
    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")

    # Section anchor & placement after Section 04 (#architecture) and before #s5 / #product-preview
    assert 'id="federation"' in landing_html
    arch_pos = landing_html.index('id="architecture"')
    fed_pos = landing_html.index('id="federation"')
    s5_pos = landing_html.index('id="s5"')
    preview_pos = landing_html.index('id="product-preview"')
    assert arch_pos < fed_pos < s5_pos < preview_pos, (
        "Expected #federation after #architecture and before #s5 and #product-preview"
    )

    # TOC rail includes #federation link
    assert 'href="#federation"' in landing_html
    assert "The Populist Data Center" in landing_html

    # Slice the federation section itself for focused copy & honesty checks
    fed_end = landing_html.index("</section>", fed_pos)
    fed_html = landing_html[fed_pos:fed_end]
    fed_lower = fed_html.lower()

    # Zero occurrences of "manifesto", zero inline styles
    assert "manifesto" not in fed_lower
    assert re.search(r"\bstyle\s*=", fed_html, re.IGNORECASE) is None

    # Core populist data center & idle-silicon thesis
    for phrase in (
        "North-Star Roadmap // The Populist Data Center",
        "Populist Data Center",
        "idle 18+ hours a day",
        "compute credits",
        "three-company monopoly",
        "01 // Idle Silicon",
        "02 // Clean Footprint",
        "03 // People-Owned",
    ):
        assert phrase in fed_html, f"Missing required federation copy: {phrase!r}"

    # Environmental thesis front-and-center
    for env_term in (
        "rooftop solar",
        "home batteries",
        "farmland",
        "water tables",
        "climate-warming",
        "hyperscaler",
    ):
        assert env_term in fed_lower, f"Missing environmental thesis term: {env_term!r}"

    # Zero Degrees heading & clickable +3°C climate footnote (wp-643.48)
    assert "Zero Degrees" in fed_html
    assert 'href="#fn-zero-degrees"' in fed_html
    assert 'id="fnref-zero-degrees"' in fed_html
    assert 'id="fn-zero-degrees"' in fed_html
    assert 'href="#fnref-zero-degrees"' in fed_html
    assert "+3&deg;C" in fed_html or "+3°C" in fed_html
    assert "3 degrees celsius" in fed_lower
    assert 'data-copy-key="landing.federation.heading"' in fed_html
    assert 'data-copy-key="landing.federation.footnote"' in fed_html

    # Confirm Human mode panel on / carries matching Zero Degrees copy with unique IDs
    human_start = landing_html.index('id="home-mode-human"')
    human_end = landing_html.index('class="hm-human-footer"', human_start)
    human_html = landing_html[human_start:human_end]
    assert "Zero Degrees" in human_html
    assert 'href="#fn-zero-degrees-human"' in human_html
    assert 'id="fnref-zero-degrees-human"' in human_html
    assert 'id="fn-zero-degrees-human"' in human_html
    assert 'href="#fnref-zero-degrees-human"' in human_html
    assert "+3°C" in human_html
    assert "3 degrees celsius" in human_html.lower()

    # Zero duplicate HTML IDs across / (including Nerd and Human panels)
    landing_ids = re.findall(r'\bid="([^"]+)"', landing_html)
    seen_ids: set[str] = set()
    dup_ids: list[str] = []
    for element_id in landing_ids:
        if element_id in seen_ids:
            dup_ids.append(element_id)
        seen_ids.add(element_id)
    assert dup_ids == [], f"Duplicate HTML IDs found on /: {dup_ids}"

    # Standalone /manifesto carries matching Zero Degrees heading and footnote
    manifesto_html = (built_dist / "manifesto" / "index.html").read_text(encoding="utf-8")
    assert "Zero Degrees" in manifesto_html
    assert 'href="#fn-zero-degrees"' in manifesto_html
    assert 'id="fnref-zero-degrees"' in manifesto_html
    assert 'id="fn-zero-degrees"' in manifesto_html
    assert 'href="#fnref-zero-degrees"' in manifesto_html
    assert "+3°C" in manifesto_html
    assert "3 degrees celsius" in manifesto_html.lower()

    # Zero remaining "planet-cooker" copy across JSON sources and built pages
    for label, text in (
        ("landing.json", (SITE_DIR / "content" / "landing.json").read_text(encoding="utf-8")),
        ("manifesto.json", (SITE_DIR / "content" / "manifesto.json").read_text(encoding="utf-8")),
        ("/", landing_html),
        ("/manifesto", manifesto_html),
    ):
        assert "planet-cooker" not in text.lower(), f"Stale 'planet-cooker' found in {label}"

    # Founder Mode manifest registers both federation.heading and federation.footnote as inline
    copy_manifest = json.loads((built_dist / "copy-manifest.json").read_text(encoding="utf-8"))
    for key in ("landing.federation.heading", "landing.federation.footnote"):
        assert key in copy_manifest["keys"], f"{key} missing from copy-manifest.json"
        assert copy_manifest["keys"][key]["mode"] == "inline"
        assert copy_manifest["keys"][key]["page"] == "landing"

    # Honest roadmap framing: Today (local + private LAN PackWire) vs Next (not live/GA yet)
    assert "Available Today" in fed_html
    assert "PackWire" in fed_html
    assert "Building Next" in fed_html
    assert "North-Star Roadmap" in fed_html
    assert "not live or ga yet" in fed_lower
    assert "public federation is now live" not in fed_lower
    assert "federation is generally available" not in fed_lower

    # Dotted-amber .term tooltips inside #federation with valid /docs/concepts/ targets
    fed_terms = re.findall(
        r'<button[^>]*class="term"[^>]*data-term="([^"]+)"[^>]*data-href="([^"]+)"',
        fed_html,
    )
    fed_term_names = {name for name, _ in fed_terms}
    assert {"decentralized federation", "idle compute"}.issubset(fed_term_names), (
        f"Expected federation & idle compute .term tooltips, got {fed_term_names}"
    )
    for _name, href in fed_terms:
        assert (built_dist / href.lstrip("/") / "index.html").is_file(), (
            f"Broken federation tooltip href: {href}"
        )

    # Compiled CSS includes de-pilled hairline classes and light-theme overrides
    styles_css = (built_dist / "static" / "styles.css").read_text(encoding="utf-8")
    for selector in (
        ".federation-section",
        ".federation-pillars",
        ".federation-roadmap",
        ".federation-stage.is-today",
        ".federation-stage.is-next",
        '[data-theme="light"] .federation-pillar-num',
    ):
        assert selector in styles_css, f"Missing CSS rule in dist/static/styles.css: {selector}"


def test_wolfeden_product_screenshots_embedded_and_theme_aware(
    built_dist: pathlib.Path,
) -> None:
    """Verify Dark/Light Desktop WolfeDen screenshots across /, /docs, /concepts, /founder."""
    stems = ("chat", "cards", "bridge", "tasks", "fleet")
    expected_files = [
        f"wolfeden-{stem}-{theme}.jpg" for stem in stems for theme in ("dark", "light")
    ]
    for fname in expected_files:
        asset_path = built_dist / "static" / fname
        assert asset_path.is_file() and asset_path.stat().st_size > 0, (
            f"Missing built screenshot asset: {fname}"
        )

    # Pure CSS theme-switching rules must be compiled into dist/static/styles.css
    styles_css = (built_dist / "static" / "styles.css").read_text(encoding="utf-8")
    for selector in (
        ".shot-img-dark",
        ".shot-img-light",
        '[data-theme="light"] .shot-img-dark',
        '[data-theme="light"] .shot-img-light',
    ):
        assert selector in styles_css, f"Missing screenshot theme rule in styles.css: {selector}"

    page_expectations = {
        "index.html": ("chat", "cards", "bridge", "tasks", "fleet"),
        "docs/index.html": ("fleet",),
        "docs/concepts/index.html": ("tasks",),
        "founder/index.html": ("chat",),
    }
    leak_re = re.compile(
        r"C:\\Users\\Dion|C:/Users/Dion|github\.com/dion-hagan/(?!wolfepack(?:/|$|[?#\"'\s<>\)\]]))",
        re.IGNORECASE,
    )

    for rel_path, expected_stems in page_expectations.items():
        page_html = (built_dist / rel_path).read_text(encoding="utf-8")
        assert not FORBIDDEN_GITHUB_RE.search(page_html), f"Forbidden GitHub URL in {rel_path}"
        assert not leak_re.search(page_html), f"Personal path/handle leak in {rel_path}"
        assert not EXTERNAL_CDN_RE.search(page_html), f"External CDN URL in {rel_path}"
        assert re.search(r"\bstyle\s*=", page_html, re.IGNORECASE) is None, (
            f"Inline style= attribute found in {rel_path}"
        )
        assert page_html.count('class="product-shot-figure') == len(expected_stems), (
            f"{rel_path}: expected {len(expected_stems)} product-shot figures"
        )

        # Every expected stem must appear as a Dark+Light pair with ?v= hash, alt text, lazy loading
        img_tags = re.findall(r"<img\b[^>]*>", page_html, re.IGNORECASE)
        for stem in expected_stems:
            for theme in ("dark", "light"):
                fname = f"wolfeden-{stem}-{theme}.jpg"
                matches = [tag for tag in img_tags if f"/static/{fname}?v=" in tag]
                assert len(matches) == 1, (
                    f"{rel_path}: expected exactly one hashed img tag for {fname}, got {matches}"
                )
                tag = matches[0]
                assert re.search(
                    rf'src="/static/{re.escape(fname)}\?v=[0-9a-f]{{12}}"', tag
                ), f"{rel_path}: {fname} missing 12-hex ?v= content hash: {tag}"
                assert f"shot-img-{theme}" in tag, f"{rel_path}: {fname} missing shot-img-{theme}"
                assert 'loading="lazy"' in tag, f"{rel_path}: {fname} missing loading=\"lazy\""
                alt_match = re.search(r'alt="([^"]*)"', tag)
                assert alt_match and len(alt_match.group(1).strip()) >= 20, (
                    f"{rel_path}: {fname} missing descriptive alt text: {tag}"
                )

    # Landing page carries all 5 desktop figure labels + mobile companion in-progress notice
    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")
    assert 'id="product-preview"' in landing_html
    for label in (
        "FIG 01 // COMMAND POST &amp; HTML REPORT CARDS",
        "FIG 02 // INTERACTIVE ACTION CARDS &amp; TIER-3 LOCKS",
        "FIG 03 // CROSS-PROJECT #BRIDGE &amp; DISPATCH CARDS",
        "FIG 04 // TASKS &amp; BEADS COCKPIT",
        "FIG 05 // LIVE QUOTAS &amp; FREE LOCAL GPU SAVINGS",
        "MOBILE COMPANION // IOS &amp; IPADOS IN PROGRESS",
    ):
        assert label in landing_html, f"Missing figure label on /: {label!r}"
    assert "iOS &amp; iPadOS companion app" in landing_html
    assert "wolfeden-mobile-" not in landing_html
    assert "wolfeden-ipad-" not in landing_html


def test_download_page_and_github_navigation_links(built_dist: pathlib.Path) -> None:
    """Verify /download installer page by platform, iOS-in-progress notice, and site-wide GitHub links."""
    download_path = built_dist / "download" / "index.html"
    assert download_path.is_file(), "Missing built /download/index.html"
    dl_html = download_path.read_text(encoding="utf-8")
    assert not FORBIDDEN_GITHUB_RE.search(dl_html)
    assert not EXTERNAL_CDN_RE.search(dl_html)
    assert re.search(r"\bstyle\s*=", dl_html, re.IGNORECASE) is None
    for required in (
        "Download WolfePack &amp; WolfeDen",
        "Windows",
        "macOS",
        "Linux",
        "iOS &amp; iPadOS Companion App",
        "In Progress",
        "https://github.com/dion-hagan/wolfepack/releases",
        "https://github.com/dion-hagan/wolfepack",
        "first-run-sandbox.py",
    ):
        assert required in dl_html, f"Missing expected /download content: {required!r}"

    # Manifest, sitemap, and search-index publish /download
    manifest = json.loads((built_dist / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["routes"]["download"] == "/download"
    sitemap_xml = (built_dist / "sitemap.xml").read_text(encoding="utf-8")
    assert "https://wolfepack.dev/download" in sitemap_xml
    search_index = json.loads((built_dist / "search-index.json").read_text(encoding="utf-8"))
    assert any(e["route"] == "/download" for e in search_index["entries"])

    # Header and footer expose Download + public GitHub repo links on every main page
    for rel in ("index.html", "download/index.html", "docs/index.html", "founder/index.html"):
        page_html = (built_dist / rel).read_text(encoding="utf-8")
        header_chunk = page_html[
            page_html.index('<header class="site-header"') : page_html.index("</header>")
        ]
        footer_chunk = page_html[
            page_html.index('<footer class="site-footer"') : page_html.index("</footer>")
        ]
        assert 'href="/download"' in header_chunk, f"Header missing /download in {rel}"
        assert 'href="https://github.com/dion-hagan/wolfepack"' in header_chunk, (
            f"Header missing GitHub link in {rel}"
        )
        assert 'href="/download"' in footer_chunk, f"Footer missing /download in {rel}"
        assert 'href="https://github.com/dion-hagan/wolfepack"' in footer_chunk, (
            f"Footer missing GitHub link in {rel}"
        )


def test_blog_index_rss_and_wiki_ordered_newest_first(built_dist: pathlib.Path) -> None:
    def _mk_post(num: str, published_date: str, section: str = "Case Studies") -> Any:
        return site_build.BlogPost(
            number=num,
            slug=f"story-{num}",
            route=f"/blog/story-{num}",
            title=f"Story {num}",
            section=section,
            category="Engineering",
            reading_time="5 min read",
            summary=f"Summary {num}",
            hero_image="/assets/blog-index-hero.jpg",
            diagram_image="",
            source_file=f"Story-{num}.md",
            published_date=published_date,
        )

    # 1. Helper sorts dates descending, numeric tie-breaks past 99, and missing dates last
    sample_posts = [
        _mk_post("09", "2026-12-29"),
        _mk_post("100", "2026-12-29"),
        _mk_post("23", "2026-12-29"),
        _mk_post("99", "2026-12-29"),
        _mk_post("14", "2026-12-21"),
        _mk_post("01", ""),
        _mk_post("bonus", "2026-12-29"),
    ]
    sorted_nums = [p.number for p in site_build._sort_blog_posts_newest_first(sample_posts)]
    assert sorted_nums == ["100", "99", "23", "09", "bonus", "14", "01"]

    # 2. /blog/index.html renders Story 23 first, sections newest-first, filter pills aligned
    blog_html = (built_dist / "blog" / "index.html").read_text(encoding="utf-8")
    sections = re.findall(
        r'<section class="section" data-filter-section="([^"]+)">(.*?)</section>',
        blog_html,
        flags=re.S,
    )
    assert len(sections) == 3, f"expected 3 blog sections, got {len(sections)}"

    pill_keys = [
        k for k in re.findall(r'data-filter-pill="([^"]+)"', blog_html) if k != "all"
    ]
    assert pill_keys == [sec_key for sec_key, _ in sections]

    section_keys: list[tuple[str, int, str]] = []
    first_card_seen: str | None = None
    for sec_key, sec_html in sections:
        cards = re.findall(r'<article class="story-card".*?</article>', sec_html, flags=re.S)
        assert cards, f"section {sec_key!r} rendered no story cards"
        card_keys: list[tuple[str, int, str]] = []
        for card in cards:
            num_m = re.search(r'<span class="story-cat">(\d+)\s*·', card)
            dt_m = re.search(r'<time class="story-date" datetime="([^"]*)"', card)
            assert num_m and dt_m, f"missing number/date metadata in card: {card[:200]}"
            if first_card_seen is None:
                first_card_seen = num_m.group(1)
            card_keys.append((dt_m.group(1), int(num_m.group(1)), num_m.group(1)))
        assert card_keys == sorted(card_keys, reverse=True), (
            f"section {sec_key!r} not sorted newest-first: {card_keys}"
        )
        section_keys.append(card_keys[0])

    assert first_card_seen == "24", f"Story 24 must render first on /blog, got {first_card_seen}"
    assert section_keys == sorted(section_keys, reverse=True), (
        f"blog sections not sorted newest-first: {section_keys}"
    )

    # 3. Built RSS feed /blog/feed.xml orders Story 23 first & uses numeric tie-breaks
    manifest = json.loads((built_dist / "manifest.json").read_text(encoding="utf-8"))
    route_to_num = {
        f"https://wolfepack.dev{p['route']}": (p["published_date"], int(p["number"]))
        for p in manifest["posts"]
    }
    feed_root = ET.fromstring((built_dist / "blog" / "feed.xml").read_text(encoding="utf-8"))
    feed_links = [item.findtext("link") or "" for item in feed_root.findall("./channel/item")]
    assert len(feed_links) == EXPECTED_POST_COUNT
    feed_order = [route_to_num[link] for link in feed_links]
    assert feed_order[0][1] == 24, f"RSS feed must lead with Story 24, got {feed_order[0]}"
    assert feed_order == sorted(feed_order, reverse=True), (
        f"RSS feed not sorted newest-first: {feed_order}"
    )

    # Synthetic RSS test verifying numeric ordering past 99
    synth_rss = site_build._render_rss_feed_xml(
        [
            _mk_post("09", "2026-12-29"),
            _mk_post("23", "2026-12-29"),
            _mk_post("99", "2026-12-29"),
            _mk_post("100", "2026-12-29"),
        ],
        base_url="https://wolfepack.dev",
    )
    synth_titles = [
        item.findtext("title") for item in ET.fromstring(synth_rss).findall("./channel/item")
    ]
    assert synth_titles == ["Story 100", "Story 99", "Story 23", "Story 09"]

    # 4. docs/wiki/Blog.md lists stories newest-first within each section
    blog_md = (WIKI_DIR / "Blog.md").read_text(encoding="utf-8")
    wiki_sections: dict[str, list[int]] = {}
    current_sec: str | None = None
    for line in blog_md.splitlines():
        sec_m = re.match(r"^##\s+(.+)$", line.strip())
        if sec_m:
            current_sec = sec_m.group(1).strip()
            wiki_sections[current_sec] = []
            continue
        post_m = re.match(r"^###\s+(\d+)\s+·\s+\[", line.strip())
        if post_m and current_sec is not None:
            wiki_sections[current_sec].append(int(post_m.group(1)))

    assert wiki_sections["Engineering Case Studies & Benchmarks"] == list(range(24, 13, -1))
    assert wiki_sections["Vision & Philosophy"] == list(range(13, 9, -1))
    assert wiki_sections["Stories From Our `v1.2.0` Engineering Sprint"] == list(range(9, 0, -1))

    # 5. docs/wiki/_Sidebar.md lists Engineering Blog bullets 23 -> 01
    sidebar_md = (WIKI_DIR / "_Sidebar.md").read_text(encoding="utf-8")
    sidebar_lines = sidebar_md.splitlines()
    idx = sidebar_lines.index("- [Blog Index](Blog)") + 1
    sidebar_nums: list[int] = []
    while idx < len(sidebar_lines):
        m = re.match(r"^\s*-\s+\[(\d+)\s+·\s+", sidebar_lines[idx])
        if not m:
            break
        sidebar_nums.append(int(m.group(1)))
        idx += 1
    assert sidebar_nums == list(range(24, 0, -1))


# ---------------------------------------------------------------------------
# 2. HTTP Server, static routes, gzip, headers, waitlist & export API
# ---------------------------------------------------------------------------


def test_server_healthz_static_gzip_headers_and_all_routes(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    srv, base, _ = _start_server(built_dist, tmp_path / "waitlist.db")
    try:
        # /healthz
        status, headers, body = _http_request(f"{base}/healthz")
        assert status == 200
        assert "no-store" in headers.get("cache-control", "")
        health = json.loads(body.decode("utf-8"))
        assert health["ok"] is True
        assert health["db_ready"] is True
        assert health["dist_ready"] is True
        assert health["posts"] == EXPECTED_POST_COUNT
        assert health["docs"] == 11
        assert health["ts"].endswith("Z")

        # / with gzip + security headers
        status, headers, body = _http_request(
            f"{base}/", headers={"Accept-Encoding": "gzip"}
        )
        assert status == 200
        assert headers.get("content-encoding") == "gzip"
        assert "accept-encoding" in headers.get("vary", "").lower()
        assert headers.get("x-content-type-options") == "nosniff"
        assert headers.get("x-frame-options") == "DENY"
        csp = headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "'unsafe-inline'" not in csp
        html_text = gzip.decompress(body).decode("utf-8")
        assert "96.2%" in html_text
        assert "99.75%" in html_text

        # /founder serves with the same hardened headers and the origin-story narrative
        status, headers, body = _http_request(f"{base}/founder")
        assert status == 200
        founder_csp = headers.get("content-security-policy", "")
        assert "default-src 'self'" in founder_csp
        assert "'unsafe-inline'" not in founder_csp
        founder_body = body.decode("utf-8")
        assert "Dion Hagan" in founder_body
        assert "Airbnb Production Infrastructure" in founder_body

        # Locally vendored founder portrait serves 200 image/jpeg
        status, headers, img_bytes = _http_request(f"{base}/static/founder-dion.jpg")
        assert status == 200
        assert headers.get("content-type", "").startswith("image/jpeg")
        assert len(img_bytes) > 10000

        # All blog, doc, founder, and asset routes return 200
        manifest = json.loads((built_dist / "manifest.json").read_text(encoding="utf-8"))
        static_routes = [
            "/blog",
            "/docs",
            "/docs/concepts",
            "/founder",
            "/manifest.json",
            "/static/styles.css",
            "/static/app.js",
            "/static/concepts.js",
        ]
        for route in static_routes:
            st, _, _ = _http_request(f"{base}{route}")
            assert st == 200, f"Expected 200 for {route}, got {st}"
        for post in manifest["posts"]:
            st, _, _ = _http_request(f"{base}{post['route']}")
            assert st == 200, f"Expected 200 for {post['route']}, got {st}"
        for doc in manifest["docs"]:
            st, _, _ = _http_request(f"{base}{doc['route']}")
            assert st == 200, f"Expected 200 for {doc['route']}, got {st}"
        for concept in manifest["concepts"]:
            st, _, _ = _http_request(f"{base}{concept['route']}")
            assert st == 200, f"Expected 200 for {concept['route']}, got {st}"
        for asset in manifest["assets"]:
            st, hdrs, _ = _http_request(f"{base}{asset}", method="HEAD")
            assert st == 200, f"Expected 200 for {asset}, got {st}"
            assert "max-age=" in hdrs.get("cache-control", "")

        # Path traversal blocked cleanly
        for bad_path in ("/../server.py", "/%2e%2e/server.py", "/assets/../../server.py"):
            st, _, _ = _http_request(f"{base}{bad_path}")
            assert st == 404
    finally:
        srv.shutdown()
        srv.server_close()


def test_waitlist_api_validation_duplicates_honeypot_ratelimit_webhook_and_export(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    # Local ephemeral webhook capture server
    webhook_received: list[dict[str, Any]] = []
    webhook_event = threading.Event()

    class _WebhookHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            pass

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n)
            webhook_received.append(json.loads(raw.decode("utf-8")))
            webhook_event.set()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

    wh_server = HTTPServer(("127.0.0.1", 0), _WebhookHandler)
    wh_thread = threading.Thread(target=wh_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    wh_thread.start()
    wh_url = f"http://127.0.0.1:{wh_server.server_address[1]}/hook"

    admin_token = "test-secret-admin-token-42"
    db_path = tmp_path / "waitlist.db"
    srv, base, log_buf = _start_server(
        built_dist,
        db_path,
        admin_token=admin_token,
        webhook_url=wh_url,
        rate_limit_max=4,
        rate_limit_window_s=60.0,
    )
    try:
        # 1. Valid signup (normalized lowercase + trimmed)
        payload = json.dumps({
            "email": "  Alice.Builder@Example.DEV  ",
            "role": "Staff Engineer",
            "stack": "Claude Code + RTX 5090",
            "website": "",
        }).encode("utf-8")
        st, _, body = _http_request(
            f"{base}/api/waitlist",
            method="POST",
            headers={"Content-Type": "application/json", "X-Forwarded-For": "203.0.113.10"},
            body=payload,
        )
        assert st == 201
        resp_obj = json.loads(body.decode("utf-8"))
        assert resp_obj["ok"] is True
        assert resp_obj["already_registered"] is False

        # Structured single-line JSON log emitted
        log_lines = [ln for ln in log_buf.getvalue().splitlines() if ln.strip()]
        assert len(log_lines) == 1
        logged = json.loads(log_lines[0])
        assert logged["event"] == "WAITLIST_SIGNUP"
        assert logged["email"] == "alice.builder@example.dev"
        assert logged["role"] == "Staff Engineer"
        assert logged["stack"] == "Claude Code + RTX 5090"
        assert logged["ts"].endswith("Z")

        # Webhook received asynchronously
        assert webhook_event.wait(timeout=3.0), "Expected webhook POST to arrive"
        assert len(webhook_received) == 1
        assert webhook_received[0]["email"] == "alice.builder@example.dev"

        # 2. Duplicate signup -> 200 already_registered=True, no PII leak, no extra log
        st, _, body = _http_request(
            f"{base}/api/waitlist",
            method="POST",
            headers={"Content-Type": "application/json", "X-Forwarded-For": "203.0.113.11"},
            body=json.dumps({"email": "alice.builder@example.dev"}).encode("utf-8"),
        )
        assert st == 200
        dup_obj = json.loads(body.decode("utf-8"))
        assert dup_obj["ok"] is True
        assert dup_obj["already_registered"] is True
        assert "Staff Engineer" not in body.decode("utf-8")
        assert len([ln for ln in log_buf.getvalue().splitlines() if ln.strip()]) == 1

        # 3. Invalid emails -> 400
        for bad_email in ("", "not-an-email", "a b@example.com", "foo..bar@example.com", "a@" + "x" * 260 + ".com"):
            st, _, body = _http_request(
                f"{base}/api/waitlist",
                method="POST",
                headers={"Content-Type": "application/json", "X-Forwarded-For": f"203.0.113.{hash(bad_email) % 200 + 20}"},
                body=json.dumps({"email": bad_email}).encode("utf-8"),
            )
            assert st == 400, f"Expected 400 for {bad_email!r}, got {st}"
            assert json.loads(body.decode("utf-8"))["error"] == "invalid_email"

        # 4. Honeypot triggered -> silent 200, NOT stored, NOT logged
        st, _, body = _http_request(
            f"{base}/api/waitlist",
            method="POST",
            headers={"Content-Type": "application/json", "X-Forwarded-For": "203.0.113.12"},
            body=json.dumps({
                "email": "bot@spammer.example",
                "website": "https://spam.example",
            }).encode("utf-8"),
        )
        assert st == 200
        assert json.loads(body.decode("utf-8"))["ok"] is True
        assert len([ln for ln in log_buf.getvalue().splitlines() if ln.strip()]) == 1

        # 5. CSV formula-injection test entry + rate limiting against spoofed leftmost XFF
        for i in range(4):
            # Attacker varies leftmost X-Forwarded-For value while proxy appends real IP on right
            st, _, _ = _http_request(
                f"{base}/api/waitlist",
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Forwarded-For": f"10.99.0.{i}, 198.51.100.7",
                },
                body=json.dumps({
                    "email": f"rl{i}@example.dev",
                    "role": "=HYPERLINK(\"bad\")" if i == 0 else "Builder",
                }).encode("utf-8"),
            )
            assert st == 201
        # 5th request from same real IP (even with new spoofed leftmost XFF) hits 429
        st, hdrs, body = _http_request(
            f"{base}/api/waitlist",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Forwarded-For": "10.99.0.99, 198.51.100.7",
            },
            body=json.dumps({"email": "rl_over@example.dev"}).encode("utf-8"),
        )
        assert st == 429
        assert "retry-after" in hdrs
        assert json.loads(body.decode("utf-8"))["error"] == "rate_limited"

        # 6. Export endpoint auth: missing/wrong token -> 401
        st, _, _ = _http_request(f"{base}/api/waitlist/export")
        assert st == 401
        st, _, _ = _http_request(
            f"{base}/api/waitlist/export",
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert st == 401

        # Valid token JSON export
        st, _, body = _http_request(
            f"{base}/api/waitlist/export",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert st == 200
        exported = json.loads(body.decode("utf-8"))
        assert exported["ok"] is True
        emails = [e["email"] for e in exported["entries"]]
        assert "alice.builder@example.dev" in emails
        assert "bot@spammer.example" not in emails
        assert exported["count"] == 5

        # Valid token CSV export (with formula neutralization)
        st, hdrs, body = _http_request(
            f"{base}/api/waitlist/export?format=csv",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert st == 200
        assert "text/csv" in hdrs.get("content-type", "")
        rows = list(csv.reader(io.StringIO(body.decode("utf-8"))))
        assert rows[0] == ["id", "email", "role", "stack", "created_at"]
        assert len(rows) == 6
        formula_row = next(r for r in rows[1:] if r[1] == "rl0@example.dev")
        assert formula_row[2].startswith("'=")
    finally:
        srv.shutdown()
        srv.server_close()
        wh_server.shutdown()
        wh_server.server_close()


def test_waitlist_rate_limit_ignores_proxy_headers_when_untrusted(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    srv, base, _ = _start_server(
        built_dist,
        tmp_path / "waitlist.db",
        rate_limit_max=2,
        trust_proxy_headers=False,
    )
    try:
        for i in range(2):
            st, _, _ = _http_request(
                f"{base}/api/waitlist",
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Forwarded-For": f"203.0.113.{50 + i}",
                },
                body=json.dumps({"email": f"direct{i}@example.dev"}).encode("utf-8"),
            )
            assert st == 201
        # 3rd request from 127.0.0.1 hits 429 despite a brand-new X-Forwarded-For header
        st, _, _ = _http_request(
            f"{base}/api/waitlist",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Forwarded-For": "203.0.113.99",
            },
            body=json.dumps({"email": "direct2@example.dev"}).encode("utf-8"),
        )
        assert st == 429
    finally:
        srv.shutdown()
        srv.server_close()


def test_waitlist_export_returns_503_when_admin_token_unset(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    srv, base, _ = _start_server(built_dist, tmp_path / "waitlist.db", admin_token="")
    try:
        st, _, body = _http_request(
            f"{base}/api/waitlist/export",
            headers={"Authorization": "Bearer anything"},
        )
        assert st == 503
        assert json.loads(body.decode("utf-8"))["error"] == "export_disabled"
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 3. DigitalOcean App Platform spec & Dockerfile structural sanity
# ---------------------------------------------------------------------------


def test_do_app_yaml_and_dockerfile_sanity() -> None:
    yaml = pytest.importorskip("yaml")
    do_spec_path = SITE_DIR / "do-app.yaml"
    dockerfile_path = SITE_DIR / "Dockerfile"
    assert do_spec_path.is_file()
    assert dockerfile_path.is_file()

    do_raw = do_spec_path.read_text(encoding="utf-8")
    assert not FORBIDDEN_GITHUB_RE.search(do_raw), "No public GitHub repo links in do-app.yaml"

    spec = yaml.safe_load(do_raw)
    assert spec["name"] == "wolfepack-site"
    services = spec["services"]
    assert len(services) == 1
    svc = services[0]
    assert svc["instance_size_slug"] == "basic-xxs"
    assert svc["instance_count"] == 1
    assert svc["http_port"] == 8080
    assert svc["dockerfile_path"] == "site/Dockerfile"
    assert svc["health_check"]["http_path"] == "/healthz"

    envs = {e["key"]: e for e in svc["envs"]}
    assert envs["WAITLIST_ADMIN_TOKEN"]["type"] == "SECRET"
    assert envs["WAITLIST_ADMIN_TOKEN"]["value"] == ""
    assert envs["WAITLIST_WEBHOOK_URL"]["type"] == "SECRET"
    assert envs["WAITLIST_WEBHOOK_URL"]["value"] == ""
    assert envs["GITHUB_WEBHOOK_SECRET"]["type"] == "SECRET"
    assert envs["GITHUB_WEBHOOK_SECRET"]["value"] == ""
    assert envs["WAITLIST_DB_PATH"]["value"] == "/app/data/waitlist.db"

    df_raw = dockerfile_path.read_text(encoding="utf-8")
    assert "FROM python:3.13-slim" in df_raw
    assert "site/build.py" in df_raw
    assert "site/ticker-baseline.json" in df_raw
    assert "COPY .git" not in df_raw
    assert "EXPOSE 8080" in df_raw
    assert "USER wolfepack" in df_raw
    assert "/healthz" in df_raw
    assert "site/server.py" in df_raw


# ---------------------------------------------------------------------------
# 3b. Live Hacker Commit Ticker (`wp-643.32`): Seed, Webhook, Dedupe, SSE
# ---------------------------------------------------------------------------


def test_commit_ticker_build_seed_and_markup(built_dist: pathlib.Path) -> None:
    baseline_path = SITE_DIR / "ticker-baseline.json"
    assert baseline_path.is_file()
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert baseline["count"] >= 786
    assert baseline["since_iso"] == "2026-12-17T04:17:32Z"

    seed_path = built_dist / "ticker-seed.json"
    assert seed_path.is_file()
    seed = json.loads(seed_path.read_text(encoding="utf-8"))
    assert seed["count"] >= 785
    assert seed["count"] >= baseline["count"]
    assert seed["since_iso"] == "2026-12-17T04:17:32Z"
    assert seed["last_ship_at"].endswith("Z")

    landing_html = (built_dist / "index.html").read_text(encoding="utf-8")
    assert 'id="commit-ticker"' in landing_html
    assert f'data-ticker-count="{seed["count"]}"' in landing_html
    assert 'data-ticker-since="2026-12-17T04:17:32Z"' in landing_html
    assert f'data-ticker-last-ship="{seed["last_ship_at"]}"' in landing_html
    assert "LIVE &middot; MAIN" in landing_html
    assert "ticker-odometer" in landing_html
    assert "ticker-delta-badge" in landing_html
    assert "ticker-flare" in landing_html
    # Strict zero-inline-style CSP guarantee
    assert re.search(r"\bstyle\s*=", landing_html, re.IGNORECASE) is None

    # WolfePack Amber ticker styling (no matrix-green / sage tokens in ticker CSS)
    styles_css = (built_dist / "static" / "styles.css").read_text(encoding="utf-8")
    ticker_css_start = styles_css.index("Live WolfePack Amber Commit Velocity Strip")
    ticker_css = styles_css[ticker_css_start:]
    for amber_token in ("#f59e0b", "#fbbf24", "#b45309", "#d97706", "ticker-scanline"):
        assert amber_token in ticker_css, f"Missing WolfePack Amber token {amber_token!r} in ticker CSS"
    assert '[data-theme="light"] .ticker-live' in ticker_css
    assert "prefers-reduced-motion: reduce" in ticker_css
    assert "var(--sage)" not in ticker_css
    assert "88, 194, 133" not in ticker_css
    assert "23, 114, 64" not in ticker_css


def test_commit_ticker_webhook_auth_dedupe_privacy_and_monotonic_seed(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    db_path = tmp_path / "ticker.db"
    seed = json.loads((built_dist / "ticker-seed.json").read_text(encoding="utf-8"))
    base_count = int(seed["count"])

    # 1. Unconfigured webhook secret returns 503
    srv_off, base_off, _ = _start_server(built_dist, db_path)
    try:
        st, _, raw = _http_request(
            f"{base_off}/api/github/push-webhook",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=b'{"ref":"refs/heads/main","after":"abc123"}',
        )
        assert st == 503
        assert json.loads(raw.decode("utf-8"))["error"] == "webhook_unconfigured"

        # GET /api/ticker works even before webhook is armed
        st_t, hdrs_t, raw_t = _http_request(f"{base_off}/api/ticker")
        assert st_t == 200
        assert hdrs_t["cache-control"] == "no-store"
        t_data = json.loads(raw_t.decode("utf-8"))
        assert t_data["ok"] is True
        assert t_data["count"] == base_count
        assert t_data["since_iso"] == "2026-12-17T04:17:32Z"
        assert t_data["commits_per_day"] > 0
        assert t_data["last_ship_at"].endswith("Z")
        assert t_data["live"] is True
        assert t_data["webhook_armed"] is False

        # HEAD /api/ticker
        st_h, hdrs_h, body_h = _http_request(f"{base_off}/api/ticker", method="HEAD")
        assert st_h == 200
        assert hdrs_h["cache-control"] == "no-store"
        assert body_h == b""
    finally:
        srv_off.shutdown()
        srv_off.server_close()

    # 2. Armed webhook checks signature, ping, branch filter, payload cap, privacy, dedupe
    secret = "super-secret-ticker-hmac-key"
    srv, base, log_buf = _start_server(
        built_dist,
        db_path,
        github_webhook_secret=secret,
    )
    try:
        # Missing signature -> 401
        bad_body = json.dumps({"ref": "refs/heads/main", "after": "a" * 40}).encode("utf-8")
        st, _, _ = _http_request(
            f"{base}/api/github/push-webhook",
            method="POST",
            headers={"Content-Type": "application/json"},
            body=bad_body,
        )
        assert st == 401

        # Invalid signature -> 401
        st, _, _ = _http_request(
            f"{base}/api/github/push-webhook",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=" + ("0" * 64),
            },
            body=bad_body,
        )
        assert st == 401

        # Oversized body -> 413
        big_body = b"x" * (site_server.MAX_WEBHOOK_BODY_BYTES + 16)
        st, _, _ = _http_request(
            f"{base}/api/github/push-webhook",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": _sign_github_payload(secret, big_body),
            },
            body=big_body,
        )
        assert st == 413

        # Ping event -> 200
        ping_body = json.dumps({"zen": "Keep it simple."}).encode("utf-8")
        st, _, raw = _http_request(
            f"{base}/api/github/push-webhook",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "ping",
                "X-Hub-Signature-256": _sign_github_payload(secret, ping_body),
            },
            body=ping_body,
        )
        assert st == 200
        assert json.loads(raw.decode("utf-8")) == {"ok": True, "event": "ping"}

        # Non-main branch -> ignored (200)
        feat_body = json.dumps(
            {
                "ref": "refs/heads/feature/secret-branch",
                "after": "b" * 40,
                "commits": [{"id": "1", "message": "should ignore"}],
            }
        ).encode("utf-8")
        st, _, raw = _http_request(
            f"{base}/api/github/push-webhook",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                "X-Hub-Signature-256": _sign_github_payload(secret, feat_body),
            },
            body=feat_body,
        )
        assert st == 200
        assert json.loads(raw.decode("utf-8"))["ignored"] is True

        # Main push with sensitive fields -> increments by len(commits), leaks NOTHING
        sensitive_msg = "SECRET_COMMIT_MESSAGE_NEVER_LEAK"
        sensitive_author = "secret-author@example.internal"
        sensitive_path = "private/secrets/vault.py"
        sensitive_repo = "https://github.com/dion-hagan/private-repo"
        sha_main = "c" * 40
        push_body = json.dumps(
            {
                "ref": "refs/heads/main",
                "after": sha_main,
                "repository": {"html_url": sensitive_repo, "full_name": "private/repo"},
                "commits": [
                    {
                        "id": "1" * 40,
                        "message": sensitive_msg,
                        "author": {"email": sensitive_author, "name": "Secret Person"},
                        "modified": [sensitive_path],
                    },
                    {
                        "id": "2" * 40,
                        "message": sensitive_msg + "_2",
                        "author": {"email": sensitive_author, "name": "Secret Person"},
                        "added": [sensitive_path],
                    },
                ],
            }
        ).encode("utf-8")
        st, _, raw = _http_request(
            f"{base}/api/github/push-webhook",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                "X-Hub-Signature-256": _sign_github_payload(secret, push_body),
            },
            body=push_body,
        )
        assert st == 200
        raw_text = raw.decode("utf-8")
        push_resp = json.loads(raw_text)
        assert push_resp["ok"] is True
        assert push_resp["count"] == base_count + 2
        assert push_resp["delta"] == 2
        assert push_resp["webhook_armed"] is True
        for forbidden in (sensitive_msg, sensitive_author, sensitive_path, sensitive_repo, sha_main):
            assert forbidden not in raw_text
            assert forbidden not in log_buf.getvalue()

        # SHA dedupe: replaying same after SHA does NOT double-increment
        st_dup, _, raw_dup = _http_request(
            f"{base}/api/github/push-webhook",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                "X-Hub-Signature-256": _sign_github_payload(secret, push_body),
            },
            body=push_body,
        )
        assert st_dup == 200
        dup_resp = json.loads(raw_dup.decode("utf-8"))
        assert dup_resp["duplicate"] is True
        assert dup_resp["count"] == base_count + 2

        # Fallback delta=1 when commits list is empty and after is non-zero non-deleted
        sha_main_2 = "d" * 40
        push_body_2 = json.dumps({"ref": "refs/heads/main", "after": sha_main_2, "commits": []}).encode("utf-8")
        st2, _, raw2 = _http_request(
            f"{base}/api/github/push-webhook",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": _sign_github_payload(secret, push_body_2),
            },
            body=push_body_2,
        )
        assert st2 == 200
        assert json.loads(raw2.decode("utf-8"))["count"] == base_count + 3
    finally:
        srv.shutdown()
        srv.server_close()

    # 3. Monotonic seed protection across restarts
    lower_dist = tmp_path / "lower_dist"
    lower_dist.mkdir()
    (lower_dist / "index.html").write_text("<html></html>", encoding="utf-8")
    (lower_dist / "ticker-seed.json").write_text(
        json.dumps({"count": base_count - 100, "since_iso": "2026-12-17T04:17:32Z", "last_ship_at": "2026-12-20T00:00:00Z"}),
        encoding="utf-8",
    )
    srv_low, base_low, _ = _start_server(lower_dist, db_path)
    try:
        st, _, raw = _http_request(f"{base_low}/api/ticker")
        assert st == 200
        assert json.loads(raw.decode("utf-8"))["count"] == base_count + 3
    finally:
        srv_low.shutdown()
        srv_low.server_close()

    higher_dist = tmp_path / "higher_dist"
    higher_dist.mkdir()
    (higher_dist / "index.html").write_text("<html></html>", encoding="utf-8")
    (higher_dist / "ticker-seed.json").write_text(
        json.dumps({"count": base_count + 50, "since_iso": "2026-12-17T04:17:32Z", "last_ship_at": "2099-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    srv_high, base_high, _ = _start_server(higher_dist, db_path)
    try:
        st, _, raw = _http_request(f"{base_high}/api/ticker")
        assert st == 200
        data_high = json.loads(raw.decode("utf-8"))
        assert data_high["count"] == base_count + 50
        assert data_high["last_ship_at"] == "2099-01-01T00:00:00Z"
    finally:
        srv_high.shutdown()
        srv_high.server_close()


def test_commit_ticker_sse_snapshot_broadcast_keepalive_cap_and_cleanup(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    secret = "sse-secret-key"
    srv, base, _ = _start_server(
        built_dist,
        tmp_path / "ticker_sse.db",
        github_webhook_secret=secret,
        ticker_max_sse_clients=1,
        ticker_keepalive_s=0.12,
    )
    parsed = urllib.parse.urlsplit(base)
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=3.0)
    try:
        conn.request("GET", "/api/ticker/stream")
        resp = conn.getresponse()
        assert resp.status == 200
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        assert hdrs["content-type"].startswith("text/event-stream")
        assert "no-store" in hdrs["cache-control"]
        assert hdrs["x-accel-buffering"] == "no"
        assert hdrs["x-content-type-options"] == "nosniff"

        # Initial snapshot frame
        snap_raw = _read_sse_chunk_until(resp, b"\n\n", timeout_s=2.0).decode("utf-8")
        assert "event: snapshot\n" in snap_raw
        snap_data_line = next(ln for ln in snap_raw.splitlines() if ln.startswith("data: "))
        snap_payload = json.loads(snap_data_line[6:])
        initial_count = snap_payload["count"]
        assert snap_payload["live"] is True
        assert srv.ticker_hub.subscriber_count() == 1

        # Bounded subscriber cap (max=1) rejects 2nd SSE client with 503 + Retry-After
        st_cap, hdrs_cap, raw_cap = _http_request(f"{base}/api/ticker/stream")
        assert st_cap == 503
        assert hdrs_cap["retry-after"] == "30"
        assert json.loads(raw_cap.decode("utf-8"))["error"] == "stream_capacity_reached"

        # Keepalive frame arrives quickly
        ka_raw = _read_sse_chunk_until(resp, b"\n\n", timeout_s=1.5).decode("utf-8")
        assert ": keepalive" in ka_raw

        # Webhook push broadcasts privacy-safe `event: commit` frame
        push_body = json.dumps(
            {
                "ref": "refs/heads/main",
                "after": "e" * 40,
                "commits": [{"id": "f" * 40, "message": "PRIVATE_SSE_LEAK_CHECK"}],
            }
        ).encode("utf-8")
        st_push, _, _ = _http_request(
            f"{base}/api/github/push-webhook",
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "push",
                "X-Hub-Signature-256": _sign_github_payload(secret, push_body),
            },
            body=push_body,
        )
        assert st_push == 200

        commit_raw = _read_sse_chunk_until(resp, b"event: commit", timeout_s=2.0)
        commit_raw += _read_sse_chunk_until(resp, b"\n\n", timeout_s=2.0)
        commit_text = commit_raw.decode("utf-8")
        assert "event: commit\n" in commit_text
        assert "PRIVATE_SSE_LEAK_CHECK" not in commit_text
        commit_data_line = next(
            ln for ln in commit_text.splitlines() if ln.startswith("data: ")
        )
        commit_payload = json.loads(commit_data_line[6:])
        assert commit_payload["count"] == initial_count + 1
        assert commit_payload["delta"] == 1

        # Disconnect releases slot cleanly (`resp.close()` releases the refcounted socket)
        resp.close()
        conn.close()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and srv.ticker_hub.subscriber_count() != 0:
            time.sleep(0.05)
        assert srv.ticker_hub.subscriber_count() == 0
    finally:
        if "resp" in locals():
            resp.close()
        conn.close()
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 4. Playwright Chromium E2E: Dark + Light, Desktop + iPad + Mobile, Waitlist
# ---------------------------------------------------------------------------


def test_playwright_e2e_themes_viewports_and_waitlist(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    from playwright.sync_api import sync_playwright

    admin_token = "e2e-export-token"
    srv, base, _ = _start_server(
        built_dist,
        tmp_path / "e2e_waitlist.db",
        admin_token=admin_token,
        rate_limit_max=20,
    )
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                viewports = [
                    ("desktop", {"width": 1440, "height": 900}),
                    ("ipad", {"width": 834, "height": 1194}),
                    ("mobile", {"width": 390, "height": 844}),
                ]
                for vp_name, vp_size in viewports:
                    context = browser.new_context(viewport=vp_size)
                    # Pre-select the technical view (`0 · Nerd`, wp-643.46)
                    # so this core E2E suite tests the technical homepage directly.
                    context.add_init_script(
                        "window.localStorage.setItem('wolfepack-home-mode', 'nerd');"
                    )
                    page = context.new_page()
                    console_errors: list[str] = []
                    page_errors: list[str] = []
                    failed_requests: list[str] = []

                    page.on(
                        "console",
                        lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
                    )
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on(
                        "response",
                        lambda resp: failed_requests.append(f"{resp.status} {resp.url}")
                        if resp.status >= 400 and "/api/waitlist" not in resp.url
                        else None,
                    )
                    page.on(
                        "requestfailed",
                        lambda req: (
                            None
                            if req.url.endswith("/api/ticker/stream")
                            and req.failure in (None, "net::ERR_ABORTED", "net::ERR_FAILED")
                            else failed_requests.append(f"FAILED {req.url} ({req.failure})")
                        ),
                    )

                    page.goto(f"{base}/", wait_until="networkidle")

                    # Default dark theme
                    assert page.locator("html").get_attribute("data-theme") == "dark"

                    # Force eager loading of every image on the page and wait with bounded timeout
                    page.evaluate(
                        """async () => {
                            const imgs = Array.from(document.images);
                            for (const img of imgs) {
                                img.loading = "eager";
                                img.scrollIntoView({ behavior: "instant", block: "center" });
                            }
                            const waitImg = (img) => img.complete
                                ? Promise.resolve()
                                : new Promise(res => {
                                    const timer = setTimeout(res, 3000);
                                    const done = () => { clearTimeout(timer); res(); };
                                    img.addEventListener("load", done, { once: true });
                                    img.addEventListener("error", done, { once: true });
                                });
                            await Promise.all(imgs.map(waitImg));
                            window.scrollTo(0, 0);
                        }"""
                    )
                    broken_imgs = page.evaluate(
                        """() => Array.from(document.images)
                            .filter(img => !img.complete || img.naturalWidth === 0)
                            .map(img => img.src)"""
                    )
                    assert broken_imgs == [], f"{vp_name}: broken images: {broken_imgs}"

                    # Zero horizontal overflow on responsive viewports
                    overflow = page.evaluate(
                        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                    )
                    assert overflow <= 1, f"{vp_name}: horizontal overflow {overflow}px"

                    # v2 editorial Reading Index + Featured Engineering Stories links (wp-643.30)
                    reading_rows = page.locator(".reading-index a.reading-row")
                    assert reading_rows.count() == 3, (
                        f"{vp_name}: expected 3 Reading Index rows"
                    )
                    story_link = page.locator(
                        f"section.ed-archive-band a.archive-row[href='{POST_10_ROUTE}']"
                    )
                    assert story_link.count() == 1, (
                        f"{vp_name}: expected Post 10 row in Featured Engineering Stories"
                    )
                    assert story_link.is_visible(), f"{vp_name}: Post 10 row must be visible"
                    assert POST_10_TITLE in story_link.inner_text(), (
                        f"{vp_name}: Post 10 row must show the Post 10 title"
                    )

                    # Toggle to Light theme & verify persistence across reload
                    page.click("[data-theme-toggle]")
                    assert page.locator("html").get_attribute("data-theme") == "light"
                    page.reload(wait_until="networkidle")
                    assert page.locator("html").get_attribute("data-theme") == "light"

                    # Toggle back to Dark theme
                    page.click("[data-theme-toggle]")
                    assert page.locator("html").get_attribute("data-theme") == "dark"

                    # Live Early Access waitlist submission + duplicate state on desktop
                    if vp_name == "desktop":
                        page.fill("#wl-email", "founder@packstudio.dev")
                        page.fill("#wl-role", "Founder / CTO")
                        page.fill("#wl-stack", "Claude Code + Gemini + RTX 5090")
                        page.click("#waitlist-form button[type='submit']")
                        status_el = page.locator("#waitlist-status")
                        status_el.wait_for(state="visible", timeout=5000)
                        assert "Early Access list" in status_el.inner_text()
                        assert "is-success" in (status_el.get_attribute("class") or "")

                        # Duplicate submission shows friendly info state
                        page.fill("#wl-email", "founder@packstudio.dev")
                        page.click("#waitlist-form button[type='submit']")
                        page.wait_for_function(
                            "() => document.getElementById('waitlist-status').classList.contains('is-info')",
                            timeout=5000,
                        )
                        assert "already on the Early Access list" in status_el.inner_text()

                        # Navigate to /blog and /docs cleanly
                        page.goto(f"{base}/blog", wait_until="networkidle")
                        assert page.locator(".story-card").count() == EXPECTED_POST_COUNT
                        page.goto(f"{base}/docs", wait_until="networkidle")
                        assert page.locator(".doc-card").count() == 11

                        # Reading Index Founder CTA inside #early-access navigates to /founder
                        page.goto(f"{base}/", wait_until="networkidle")
                        founder_cta = page.locator(
                            "#early-access .reading-index a.reading-row[href='/founder']"
                        )
                        assert founder_cta.count() == 1, (
                            "Landing page must expose one Founder CTA in the Reading Index"
                        )
                        founder_cta.scroll_into_view_if_needed()
                        founder_cta.click()
                        page.wait_for_url("**/founder", timeout=5000)
                        assert page.locator("table.founder-comparison-table tbody tr").count() == 5
                        assert page.locator(".creed-card").count() == 3
                        assert page.locator("a[href='/#early-access']").count() >= 1

                        # Featured Engineering Stories Post 10 row navigates to the article
                        page.goto(f"{base}/", wait_until="networkidle")
                        story_link = page.locator(
                            f"section.ed-archive-band a.archive-row[href='{POST_10_ROUTE}']"
                        )
                        story_link.scroll_into_view_if_needed()
                        story_link.click()
                        page.wait_for_url(f"**{POST_10_ROUTE}", timeout=5000)
                        assert POST_10_TITLE in page.locator("h1").first.inner_text()

                    assert console_errors == [], f"{vp_name}: console errors: {console_errors}"
                    assert page_errors == [], f"{vp_name}: page errors: {page_errors}"
                    assert failed_requests == [], f"{vp_name}: failed requests: {failed_requests}"
                    context.close()
            finally:
                browser.close()

        # Confirm Playwright signup persisted cleanly in SQLite export
        st, _, body = _http_request(
            f"{base}/api/waitlist/export",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert st == 200
        exported = json.loads(body.decode("utf-8"))
        assert exported["count"] == 1
        assert exported["entries"][0]["email"] == "founder@packstudio.dev"
    finally:
        srv.shutdown()
        srv.server_close()
