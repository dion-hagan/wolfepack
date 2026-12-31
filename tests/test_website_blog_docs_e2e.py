"""Exhaustive HTTP, SEO, Link-Crawl, and Playwright Chromium E2E tests (`wp-643.2`/`wp-643.3`).

Verifies:
  1. All 14 Engineering Blog posts, all 9 Wiki Architecture Docs, the `/founder` origin-story
     page, and all 39 bundled assets compile cleanly from `docs/wiki/` with ZERO 404s,
     ZERO broken links/images, ZERO `raw.githubusercontent.com` / public
     `github.com/dion-hagan/wolfepack` URLs, and ZERO private app identifiers. The ONLY
     external `<a href>` on the whole site is the Forbes Tech Council essay linked from
     `/founder`, and it must open with `target="_blank"` + `rel="noopener noreferrer"`.
  2. Canonical domain `https://wolfepack.dev` default AND `SITE_BASE_URL` build-time +
     runtime overrides across `<link rel="canonical">`, OpenGraph (`og:*`), Twitter cards,
     `/sitemap.xml`, `/robots.txt`, `/blog/feed.xml`, and `/healthz`.
  3. `site/do-app.yaml` commented `wolfepack.dev` PRIMARY domain block & `SITE_BASE_URL`.
  4. Playwright Chromium E2E across Dark + Light themes and Desktop (1440x900) +
     iPad (768x1024) + Mobile (390x844) viewports:
       - Zero console errors, zero pageerrors, zero 4xx/5xx, zero broken images,
         zero horizontal overflow
       - Sticky TOC on desktop + collapsible `<details>` TOC on iPad/mobile
       - Interactive client-side instant search & filter pills on `/blog` and `/docs`,
         including the `/founder` page surfacing under the `Page · Founder` badge
       - Copyable code block (`[data-copy-code]` -> `Copied!`)
       - Blog prev/next story navigation
       - Dark & Light SVG diagram rendering
       - `/founder` in both themes at every viewport: 5-row comparison table, 3-pillar
         creed, safe Forbes link, Post 13 + `/#early-access` further-reading links
       - Landing Founder teaser band above `#early-access`, clickable through to `/founder`
       - Live `POST /api/waitlist` submission
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import io
import json
import pathlib
import re
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"

DEFAULT_CANONICAL_BASE = "https://wolfepack.dev"
PREVIEW_BASE = "https://preview.ondigitalocean.app"

FOUNDER_ROUTE = "/founder"
POST_13_ROUTE = "/blog/owning-your-own-engine-local-ai-cloud-freedom-and-pack-stride"
POST_14_ROUTE = "/blog/benchmarked-in-an-afternoon-local-model-upgrades-in-wolfeden"
POST_15_ROUTE = "/blog/measuring-the-whole-machine-a-three-layer-verification-suite"
# Derive expected catalog counts from docs/wiki so parallel blog posts stay green.
EXPECTED_POST_COUNT = len(
    re.findall(r"^###\s+\d+\s+·\s+\[", (WIKI_DIR / "Blog.md").read_text(encoding="utf-8"), re.M)
)
EXPECTED_ASSET_COUNT = sum(1 for p in (WIKI_DIR / "assets").iterdir() if p.is_file())
assert EXPECTED_POST_COUNT >= 15
assert EXPECTED_ASSET_COUNT >= 42
# The ONLY external <a href> permitted on /founder.
FORBES_FOUNDER_ARTICLE_URL = (
    "https://www.forbes.com/councils/forbestechcouncil/2026/12/10/"
    "the-agent-development-lifecycle-is-the-new-cicd/"
)
# Public GitHub repository and release links permitted site-wide (header, footer, /download).
PUBLIC_GITHUB_URLS = {
    "https://github.com/dion-hagan/wolfepack",
    "https://github.com/dion-hagan/wolfepack/releases",
    "https://github.com/dion-hagan/wolfepack/releases/latest",
}
# External citation / repo links required on the v2 editorial landing page (/).
LANDING_CITATION_URLS = {
    "https://morleymedia.dev",
    "https://grahammorley.dev",
    "https://github.com/dion-hagan/wolfepack",
}

FORBIDDEN_GITHUB_RE = re.compile(
    r"raw\.githubusercontent\.com|github\.com/dion-hagan/(?!wolfepack(?:/|$|[?#\"'\s<>\)\]]))",
    re.IGNORECASE,
)

# Private-app leak guard (assembled from code points so test source stays clean).
_FORBIDDEN_PRIVATE_RE = re.compile(
    "|".join(
        re.escape("".join(chr(c) for c in seq))
        for seq in (
            (98, 101, 97, 116, 115, 116, 97, 115, 104),
            (98, 101, 97, 116, 45, 115, 116, 97, 115, 104),
            (98, 101, 97, 116, 95, 115, 116, 97, 115, 104),
            (100, 117, 97, 108, 45, 118, 105, 100, 101, 111, 45, 119, 97, 108, 108),
        )
    ),
    re.IGNORECASE,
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


site_build = _load_module("wolfepack_site_build", SITE_DIR / "build.py")
site_server = _load_module("wolfepack_site_server", SITE_DIR / "server.py")


class _PageInspector(HTMLParser):
    """Collects canonical link, OG/Twitter meta tags, `<a href>`, and `<img src>`."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.canonical: str | None = None
        self.rss_alternate: str | None = None
        self.meta_props: dict[str, str] = {}
        self.meta_names: dict[str, str] = {}
        self.hrefs: list[str] = []
        self.anchor_attrs: list[dict[str, str]] = []
        self.img_srcs: list[str] = []
        self.has_toc: bool = False
        self.has_article_nav: bool = False
        self.code_copy_buttons: int = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "link":
            rel = amap.get("rel", "").lower().split()
            if "canonical" in rel:
                self.canonical = amap.get("href", "")
            if "alternate" in rel and amap.get("type", "").lower() == "application/rss+xml":
                self.rss_alternate = amap.get("href", "")
        elif t == "meta":
            if "property" in amap:
                self.meta_props[amap["property"].lower()] = amap.get("content", "")
            if "name" in amap:
                self.meta_names[amap["name"].lower()] = amap.get("content", "")
        elif t == "a":
            href = amap.get("href", "").strip()
            if href:
                self.hrefs.append(href)
            self.anchor_attrs.append(
                {
                    "href": href,
                    "target": amap.get("target", ""),
                    "rel": amap.get("rel", ""),
                }
            )
        elif t == "img":
            src = amap.get("src", "").strip()
            if src:
                self.img_srcs.append(src)
        elif t == "details" and "data-toc" in amap:
            self.has_toc = True
        elif t == "nav" and "article-nav" in amap.get("class", "").split():
            self.has_article_nav = True
        elif t == "button" and "data-copy-code" in amap:
            self.code_copy_buttons += 1


def _start_server(
    dist_dir: pathlib.Path,
    db_path: pathlib.Path,
    *,
    site_base_url: str | None = None,
    admin_token: str = "",
    github_webhook_secret: str = "",
    ticker_keepalive_s: float = 25.0,
    rate_limit_max: int = 30,
) -> tuple[Any, str]:
    srv = site_server.create_server(
        dist_dir=dist_dir,
        db_path=db_path,
        host="127.0.0.1",
        port=0,
        site_base_url=site_base_url,
        admin_token=admin_token,
        github_webhook_secret=github_webhook_secret,
        ticker_keepalive_s=ticker_keepalive_s,
        rate_limit_max=rate_limit_max,
        log_stream=io.StringIO(),
    )
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _http_get(url: str, *, method: str = "GET") -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        return err.code, hdrs, err.read()


@pytest.fixture(scope="module")
def default_built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wolfepack_site_643_2")
    result = site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=SITE_DIR / "static",
        out_dir=out_dir,
    )
    assert result.base_url == DEFAULT_CANONICAL_BASE
    assert len(result.posts) == EXPECTED_POST_COUNT
    assert len(result.docs) == 11
    assert len(result.concepts) == 20
    assert len(result.assets) == EXPECTED_ASSET_COUNT
    return out_dir


# ---------------------------------------------------------------------------
# 1. Exhaustive HTTP 200, SEO/OG/Sitemap/Robots/RSS & Link/Image Crawl
# ---------------------------------------------------------------------------


def test_all_pages_assets_seo_links_and_zero_404s(
    default_built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    srv, base = _start_server(default_built_dist, tmp_path / "waitlist.db")
    try:
        manifest = json.loads((default_built_dist / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["base_url"] == DEFAULT_CANONICAL_BASE
        assert manifest["counts"]["posts"] == EXPECTED_POST_COUNT
        assert manifest["counts"]["docs"] == 11
        assert manifest["counts"]["concepts"] == 20
        assert manifest["counts"]["assets"] == EXPECTED_ASSET_COUNT
        assert manifest["routes"]["download"] == "/download"
        assert manifest["routes"]["founder"] == FOUNDER_ROUTE
        assert manifest["routes"]["concepts"] == "/docs/concepts"

        # Core discovery & health endpoints
        st, _, body = _http_get(f"{base}/healthz")
        assert st == 200
        health = json.loads(body.decode("utf-8"))
        assert health["ok"] is True
        assert health["base_url"] == DEFAULT_CANONICAL_BASE
        assert health["posts"] == EXPECTED_POST_COUNT
        assert health["docs"] == 11

        # /robots.txt
        st, hdrs, body = _http_get(f"{base}/robots.txt")
        assert st == 200
        assert "text/plain" in hdrs.get("content-type", "")
        robots_txt = body.decode("utf-8")
        assert "User-agent: *" in robots_txt
        assert "Allow: /" in robots_txt
        assert f"Sitemap: {DEFAULT_CANONICAL_BASE}/sitemap.xml" in robots_txt

        # /sitemap.xml
        st, hdrs, body = _http_get(f"{base}/sitemap.xml")
        assert st == 200
        assert "xml" in hdrs.get("content-type", "")
        sitemap_xml = body.decode("utf-8")
        assert not FORBIDDEN_GITHUB_RE.search(sitemap_xml)
        sm_root = ET.fromstring(sitemap_xml)
        ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        locs = [el.text for el in sm_root.findall("sm:url/sm:loc", ns) if el.text]

        expected_routes = (
            ["/", "/download", "/blog", "/docs", "/docs/concepts", FOUNDER_ROUTE]
            + [p["route"] for p in manifest["posts"]]
            + [d["route"] for d in manifest["docs"]]
            + [c["route"] for c in manifest["concepts"]]
        )
        expected_locs = [
            f"{DEFAULT_CANONICAL_BASE}/" if r == "/" else f"{DEFAULT_CANONICAL_BASE}{r}"
            for r in expected_routes
        ]
        assert len(locs) == 6 + EXPECTED_POST_COUNT + 11 + 20
        assert set(locs) == set(expected_locs)
        assert f"{DEFAULT_CANONICAL_BASE}/download" in locs
        assert f"{DEFAULT_CANONICAL_BASE}{FOUNDER_ROUTE}" in locs
        assert f"{DEFAULT_CANONICAL_BASE}/docs/concepts" in locs
        assert f"{DEFAULT_CANONICAL_BASE}{POST_14_ROUTE}" in locs
        assert f"{DEFAULT_CANONICAL_BASE}{POST_15_ROUTE}" in locs

        # /blog/feed.xml (RSS 2.0)
        st, hdrs, body = _http_get(f"{base}/blog/feed.xml")
        assert st == 200
        assert "xml" in hdrs.get("content-type", "")
        feed_xml = body.decode("utf-8")
        assert not FORBIDDEN_GITHUB_RE.search(feed_xml)
        feed_root = ET.fromstring(feed_xml)
        items = feed_root.findall("./channel/item")
        assert len(items) == EXPECTED_POST_COUNT
        feed_links = {item.findtext("link") for item in items}
        expected_post_links = {
            f"{DEFAULT_CANONICAL_BASE}{p['route']}" for p in manifest["posts"]
        }
        assert feed_links == expected_post_links

        # /search-index.json
        st, hdrs, body = _http_get(f"{base}/search-index.json")
        assert st == 200
        assert "application/json" in hdrs.get("content-type", "")
        search_idx = json.loads(body.decode("utf-8"))
        assert search_idx["count"] == EXPECTED_POST_COUNT + 11 + 20 + 3
        assert sum(1 for e in search_idx["entries"] if e["type"] == "blog") == EXPECTED_POST_COUNT
        assert sum(1 for e in search_idx["entries"] if e["type"] == "doc") == 11
        assert sum(1 for e in search_idx["entries"] if e["type"] == "concept") == 20
        assert sum(1 for e in search_idx["entries"] if e["type"] == "page") == 3
        founder_entries = [e for e in search_idx["entries"] if e["route"] == FOUNDER_ROUTE]
        assert len(founder_entries) == 1
        assert founder_entries[0]["type"] == "page"
        founder_blob = json.dumps(founder_entries[0], ensure_ascii=False)
        for term in ("Dion Hagan", "Harvard", "Computer Science at Harvard", "Hugo", "spinnaker-mcp", "Airbnb", "WolfePack"):
            assert term in founder_blob, f"Missing {term!r} in search-index.json /founder entry"
        assert not FORBIDDEN_GITHUB_RE.search(body.decode("utf-8"))
        assert not _FORBIDDEN_PRIVATE_RE.search(body.decode("utf-8"))

        # ALL bundled assets return HTTP 200
        assert len(manifest["assets"]) == EXPECTED_ASSET_COUNT
        for asset_url in manifest["assets"]:
            st, _, _ = _http_get(f"{base}{asset_url}", method="HEAD")
            assert st == 200, f"Asset 404/error: {asset_url} -> {st}"

        # Crawl EVERY single HTML page: /, /blog, /docs, /founder, 14 blog posts, 9 docs, 16 concepts
        checked_targets: dict[str, int] = {}
        total_code_copy_buttons = 0
        total_mermaid_svgs = 0

        for route in expected_routes:
            st, hdrs, body = _http_get(f"{base}{route}")
            assert st == 200, f"Page failed: {route} -> {st}"
            assert "text/html" in hdrs.get("content-type", "")
            page_text = body.decode("utf-8")

            # Strict leak gates & zero raw Mermaid source code blocks
            assert not FORBIDDEN_GITHUB_RE.search(page_text), f"GitHub URL leak on {route}"
            assert not _FORBIDDEN_PRIVATE_RE.search(page_text), f"Private app leak on {route}"
            assert 'class="language-mermaid"' not in page_text, (
                f"Unrendered Mermaid code block on {route}"
            )
            total_mermaid_svgs += page_text.count('class="diagram-figure mermaid-figure"')

            parser = _PageInspector()
            parser.feed(page_text)

            expected_canonical = (
                f"{DEFAULT_CANONICAL_BASE}/" if route == "/" else f"{DEFAULT_CANONICAL_BASE}{route}"
            )
            assert parser.canonical == expected_canonical, f"Bad canonical on {route}: {parser.canonical}"
            assert parser.rss_alternate == f"{DEFAULT_CANONICAL_BASE}/blog/feed.xml"
            assert parser.meta_props.get("og:title"), f"Missing og:title on {route}"
            assert parser.meta_props.get("og:description"), f"Missing og:description on {route}"
            assert parser.meta_props.get("og:url") == expected_canonical
            og_img = parser.meta_props.get("og:image", "")
            assert og_img.startswith(f"{DEFAULT_CANONICAL_BASE}/assets/"), (
                f"og:image not bundled under canonical domain on {route}: {og_img}"
            )
            assert parser.meta_names.get("twitter:card") == "summary_large_image"
            assert parser.meta_names.get("twitter:title")
            assert parser.meta_names.get("twitter:description")
            assert parser.meta_names.get("twitter:image") == og_img

            # Verify og:image resolves with HTTP 200
            og_path = urllib.parse.urlsplit(og_img).path
            if og_path not in checked_targets:
                checked_targets[og_path] = _http_get(f"{base}{og_path}", method="HEAD")[0]
            assert checked_targets[og_path] == 200, f"og:image failed: {og_path}"

            # Verify EVERY <a href> on the page
            for href in parser.hrefs:
                assert not FORBIDDEN_GITHUB_RE.search(href), f"Forbidden link on {route}: {href}"
                if href.startswith(("#", "mailto:")):
                    continue
                if href.startswith(("http://", "https://")):
                    # Allow only explicitly vetted external links: public GitHub repo/releases
                    # site-wide, Forbes on /founder, and the kindred reading domains on /.
                    if href in PUBLIC_GITHUB_URLS:
                        continue
                    if route == FOUNDER_ROUTE:
                        assert href == FORBES_FOUNDER_ARTICLE_URL, (
                            f"Unexpected external <a href> on {route}: {href}"
                        )
                    elif route == "/":
                        assert href in LANDING_CITATION_URLS, (
                            f"Unexpected external <a href> on {route}: {href}"
                        )
                    else:
                        raise AssertionError(
                            f"Unexpected external <a href> on {route}: {href}"
                        )
                    continue
                clean_path = href.split("#", 1)[0].split("?", 1)[0] or "/"
                if clean_path not in checked_targets:
                    checked_targets[clean_path] = _http_get(f"{base}{clean_path}", method="HEAD")[0]
                assert checked_targets[clean_path] == 200, (
                    f"Broken link on {route}: {href} -> {checked_targets[clean_path]}"
                )

            # Verify EVERY <img src> on the page
            for src in parser.img_srcs:
                assert not FORBIDDEN_GITHUB_RE.search(src), f"Forbidden img src on {route}: {src}"
                if route == FOUNDER_ROUTE and src.startswith("/static/founder-dion.jpg?v="):
                    assert re.match(r"^/static/founder-dion\.jpg\?v=[0-9a-f]{12}$", src), (
                        f"Malformed cache-busted portrait src on {route}: {src}"
                    )
                    img_path = src.split("?", 1)[0]
                    if img_path not in checked_targets:
                        st_img, img_hdrs, _ = _http_get(f"{base}{img_path}", method="HEAD")
                        checked_targets[img_path] = st_img
                        assert img_hdrs.get("content-type", "").startswith("image/jpeg")
                    assert checked_targets[img_path] == 200, f"Broken image on {route}: {src}"
                    continue
                if route in {"/", "/docs", "/docs/concepts", FOUNDER_ROUTE} and src.startswith(
                    "/static/wolfeden-"
                ):
                    assert re.match(
                        r"^/static/wolfeden-(?:chat|cards|bridge|tasks|fleet)-(?:dark|light)\.jpg\?v=[0-9a-f]{12}$",
                        src,
                    ), f"Malformed cache-busted screenshot src on {route}: {src}"
                    img_path = src.split("?", 1)[0]
                    if img_path not in checked_targets:
                        st_img, img_hdrs, _ = _http_get(f"{base}{img_path}", method="HEAD")
                        checked_targets[img_path] = st_img
                        assert img_hdrs.get("content-type", "").startswith("image/jpeg")
                    assert checked_targets[img_path] == 200, f"Broken image on {route}: {src}"
                    continue
                assert src.startswith("/assets/"), f"Non-bundled img src on {route}: {src}"
                if src not in checked_targets:
                    checked_targets[src] = _http_get(f"{base}{src}", method="HEAD")[0]
                assert checked_targets[src] == 200, f"Broken image on {route}: {src}"

            # Landing page: Founder link in header nav, footer nav, and v2 Reading Index,
            # plus verified safe rel="noopener noreferrer" on allowed external citations.
            if route == "/":
                header_html = page_text[
                    page_text.index('<header class="site-header"') : page_text.index("</header>")
                ]
                footer_html = page_text[
                    page_text.index('<footer class="site-footer"') : page_text.index("</footer>")
                ]
                assert 'href="/founder"' in header_html, "Missing /founder link in header nav"
                assert 'href="/founder"' in footer_html, "Missing /founder link in footer nav"
                assert "manifesto" not in header_html.lower(), "Header nav must not say manifesto"
                assert "manifesto" not in footer_html.lower(), "Footer nav must not say manifesto"
                assert "manifesto" not in page_text.lower(), "Landing page must not say manifesto"

                early_access_at = page_text.index('id="early-access"')
                early_access_html = page_text[
                    early_access_at : page_text.index("</section>", early_access_at)
                ]
                assert 'class="reading-index"' in early_access_html, (
                    "Landing #early-access must include the v2 .reading-index"
                )
                assert 'class="reading-row" href="/founder"' in early_access_html, (
                    "Reading Index must link to /founder"
                )

                for citation_url in LANDING_CITATION_URLS:
                    citation_anchors = [
                        a for a in parser.anchor_attrs if a["href"] == citation_url
                    ]
                    assert citation_anchors, f"Missing citation link on /: {citation_url}"
                    for citation in citation_anchors:
                        assert citation["target"] == "_blank", (
                            f"Citation link must open in a new tab: {citation}"
                        )
                        assert set(citation["rel"].split()) == {"noopener", "noreferrer"}, (
                            f'Citation link must carry rel="noopener noreferrer": {citation}'
                        )

            # /founder: safe external Forbes link + Post 13 & Early Access further-reading links
            if route == FOUNDER_ROUTE:
                forbes_anchors = [
                    a for a in parser.anchor_attrs if a["href"] == FORBES_FOUNDER_ARTICLE_URL
                ]
                assert len(forbes_anchors) == 1, (
                    f"Expected exactly one Forbes link on /founder, got {len(forbes_anchors)}"
                )
                forbes = forbes_anchors[0]
                assert forbes["target"] == "_blank", f"Forbes link must open in a new tab: {forbes}"
                assert set(forbes["rel"].split()) == {"noopener", "noreferrer"}, (
                    f'Forbes link must carry rel="noopener noreferrer": {forbes}'
                )
                # The Forbes URL is the only non-GitHub external href on /founder
                external_hrefs = [
                    h
                    for h in parser.hrefs
                    if h.startswith(("http://", "https://")) and h not in PUBLIC_GITHUB_URLS
                ]
                assert external_hrefs == [FORBES_FOUNDER_ARTICLE_URL], (
                    f"Unexpected external hrefs on /founder: {external_hrefs}"
                )
                assert POST_13_ROUTE in parser.hrefs, "Missing Post 13 link on /founder"
                assert "/#early-access" in parser.hrefs, "Missing /#early-access CTA on /founder"
                assert "Dion Hagan" in page_text
                assert "The Inflection Point: Early AI Tooling at Scale" in page_text
                assert "spinnaker-mcp" in page_text
                assert "avatars.githubusercontent.com" not in page_text
                assert re.search(r"\bstyle\s*=", page_text, re.IGNORECASE) is None, (
                    "/founder must contain zero inline style= attributes"
                )

            # Story, Doc & Concept detail pages must have TOC and prev/next navigation
            if route.startswith("/blog/") or (
                route.startswith("/docs/") and route != "/docs/concepts"
            ):
                assert parser.has_toc, f"Missing Table of Contents on {route}"
                assert parser.has_article_nav, f"Missing prev/next nav on {route}"
                total_code_copy_buttons += parser.code_copy_buttons

        assert total_mermaid_svgs == 7, (
            f"Expected all 7 wiki Mermaid blocks compiled to inline SVG, found {total_mermaid_svgs}"
        )
        assert total_code_copy_buttons >= 2, (
            "Expected non-diagram copyable code blocks across compiled docs"
        )

        # 404 page: returns 404, emits noindex, and omits self-referencing /404 canonical
        st_404, _, body_404 = _http_get(f"{base}/does-not-exist-anywhere")
        assert st_404 == 404
        p404 = _PageInspector()
        p404.feed(body_404.decode("utf-8"))
        assert p404.canonical is None
        assert "noindex" in p404.meta_names.get("robots", "")
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 2. SITE_BASE_URL build-time + runtime override tests
# ---------------------------------------------------------------------------


def test_site_base_url_build_and_runtime_overrides(
    default_built_dist: pathlib.Path,
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A) Build-time override via SITE_BASE_URL env var
    monkeypatch.setenv("SITE_BASE_URL", f"{PREVIEW_BASE}/")
    preview_dist = tmp_path / "preview_dist"
    res = site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=SITE_DIR / "static",
        out_dir=preview_dist,
    )
    assert res.base_url == PREVIEW_BASE

    index_html = (preview_dist / "index.html").read_text(encoding="utf-8")
    assert f'<link rel="canonical" href="{PREVIEW_BASE}/">' in index_html
    assert f'property="og:url" content="{PREVIEW_BASE}/"' in index_html
    assert f'property="og:image" content="{PREVIEW_BASE}/assets/blog-index-hero.jpg"' in index_html
    assert DEFAULT_CANONICAL_BASE not in index_html

    sitemap_xml = (preview_dist / "sitemap.xml").read_text(encoding="utf-8")
    assert f"<loc>{PREVIEW_BASE}/blog</loc>" in sitemap_xml
    assert f"<loc>{PREVIEW_BASE}{FOUNDER_ROUTE}</loc>" in sitemap_xml
    assert DEFAULT_CANONICAL_BASE not in sitemap_xml

    robots_txt = (preview_dist / "robots.txt").read_text(encoding="utf-8")
    assert f"Sitemap: {PREVIEW_BASE}/sitemap.xml" in robots_txt

    feed_xml = (preview_dist / "blog" / "feed.xml").read_text(encoding="utf-8")
    assert f"<link>{PREVIEW_BASE}/blog</link>" in feed_xml
    assert DEFAULT_CANONICAL_BASE not in feed_xml

    # B) Runtime override in site/server.py serving a default wolfepack.dev build
    monkeypatch.delenv("SITE_BASE_URL", raising=False)
    srv, base = _start_server(
        default_built_dist,
        tmp_path / "runtime_override.db",
        site_base_url=PREVIEW_BASE,
    )
    try:
        st, _, body = _http_get(f"{base}/healthz")
        assert st == 200
        assert json.loads(body.decode("utf-8"))["base_url"] == PREVIEW_BASE

        for route in (
            "/",
            "/blog",
            "/docs",
            FOUNDER_ROUTE,
            "/docs/harness-architecture",
            "/sitemap.xml",
            "/robots.txt",
            "/blog/feed.xml",
            "/manifest.json",
        ):
            st, _, body = _http_get(f"{base}{route}")
            assert st == 200
            text = body.decode("utf-8")
            assert PREVIEW_BASE in text, f"Expected runtime override {PREVIEW_BASE} on {route}"
            assert DEFAULT_CANONICAL_BASE not in text, (
                f"Stale default canonical URL remained on {route}"
            )

        # 404 response also reflects runtime SITE_BASE_URL override
        st_nf, _, body_nf = _http_get(f"{base}/definitely-not-found")
        assert st_nf == 404
        nf_text = body_nf.decode("utf-8")
        assert PREVIEW_BASE in nf_text
        assert DEFAULT_CANONICAL_BASE not in nf_text
    finally:
        srv.shutdown()
        srv.server_close()

    # C) Invalid URL schemes & unsafe link schemes rejected cleanly
    with pytest.raises(ValueError):
        site_build.normalize_base_url("javascript:alert(1)")
    with pytest.raises(ValueError):
        site_server.normalize_base_url("ftp://wolfepack.dev")
    assert site_build.resolve_link_url("javascript:alert(1)", {}) == "#"
    assert site_build.resolve_link_url("data:text/html,hi", {}) == "#"
    assert site_build.resolve_link_url("vbscript:msgbox(1)", {}) == "#"
    assert site_build.resolve_link_url("mailto:hi@wolfepack.dev", {}) == "mailto:hi@wolfepack.dev"


# ---------------------------------------------------------------------------
# 3. DigitalOcean App Platform custom domain block sanity
# ---------------------------------------------------------------------------


def test_do_app_yaml_has_wolfepack_dev_domain_and_base_url() -> None:
    yaml = pytest.importorskip("yaml")
    do_raw = (SITE_DIR / "do-app.yaml").read_text(encoding="utf-8")
    assert "# domains:" in do_raw
    assert "#   - domain: wolfepack.dev" in do_raw
    assert "#     type: PRIMARY" in do_raw

    spec = yaml.safe_load(do_raw)
    envs = {e["key"]: e for e in spec["services"][0]["envs"]}
    assert envs["SITE_BASE_URL"]["value"] == DEFAULT_CANONICAL_BASE


# ---------------------------------------------------------------------------
# 4. Playwright Chromium E2E: Dark/Light, Desktop/iPad/Mobile, Search, TOC, Copy, Nav
# ---------------------------------------------------------------------------


def _assert_no_broken_images_or_overflow(page: Any, label: str) -> None:
    page.evaluate(
        """async () => {
            const imgs = Array.from(document.images);
            for (const img of imgs) {
                img.loading = "eager";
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
        }"""
    )
    broken = page.evaluate(
        """() => Array.from(document.images)
            .filter(img => !img.complete || img.naturalWidth === 0)
            .map(img => img.src)"""
    )
    assert broken == [], f"{label}: broken images: {broken}"

    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1, f"{label}: horizontal overflow {overflow}px"


def _assert_founder_page_contract(page: Any, label: str) -> None:
    """Compare table, portrait + Hugo tooltip, inflection section, 3-pillar creed, and links on `/founder`."""
    body_text = page.locator("main").inner_text()
    assert "Dion Hagan" in body_text, f"{label}: missing Dion Hagan"
    assert "The Inflection Point: Early AI Tooling at Scale" in body_text, (
        f"{label}: missing inflection point heading"
    )
    assert "spinnaker-mcp" in body_text, f"{label}: missing spinnaker-mcp"

    # Portrait card uses locally vendored founder-dion.jpg?v=...
    portrait = page.locator(".founder-portrait-media img")
    assert portrait.count() == 1, f"{label}: expected 1 founder portrait image"
    portrait_src = portrait.get_attribute("src") or ""
    assert re.match(r"^/static/founder-dion\.jpg\?v=[0-9a-f]{12}$", portrait_src), (
        f"{label}: unexpected portrait src {portrait_src!r}"
    )

    # Hugo paw-print badge button & accessible tooltip interaction (tap/click + Escape + outside click)
    paw_btn = page.locator(".founder-paw-btn")
    tooltip = page.locator("#hugo-tooltip")
    assert paw_btn.count() == 1 and tooltip.count() == 1, f"{label}: missing Hugo paw tooltip"
    assert paw_btn.get_attribute("aria-expanded") == "false"
    btn_box = paw_btn.bounding_box()
    assert btn_box is not None and btn_box["width"] >= 44 and btn_box["height"] >= 44, (
        f"{label}: paw button touch target too small: {btn_box}"
    )
    paw_btn.click()
    assert paw_btn.get_attribute("aria-expanded") == "true"
    page.wait_for_function(
        "() => window.getComputedStyle(document.getElementById('hugo-tooltip')).visibility === 'visible'",
        timeout=3000,
    )
    assert "Meet Hugo — my dog and the muse behind WolfePack." in tooltip.inner_text()
    tip_box = tooltip.bounding_box()
    vp = page.viewport_size
    assert tip_box is not None and vp is not None
    assert tip_box["x"] >= -1 and (tip_box["x"] + tip_box["width"]) <= vp["width"] + 1, (
        f"{label}: Hugo tooltip overflows viewport: {tip_box} vs {vp}"
    )
    # Escape closes tooltip cleanly
    page.keyboard.press("Escape")
    assert paw_btn.get_attribute("aria-expanded") == "false"
    page.wait_for_function(
        "() => window.getComputedStyle(document.getElementById('hugo-tooltip')).visibility === 'hidden'",
        timeout=3000,
    )
    # Click to reopen, then click outside heading to close
    paw_btn.click()
    assert paw_btn.get_attribute("aria-expanded") == "true"
    page.locator("h1").first.click()
    assert paw_btn.get_attribute("aria-expanded") == "false"

    rows = page.locator("table.founder-comparison-table tbody tr")
    assert rows.count() == 5, f"{label}: expected 5 comparison-table rows, got {rows.count()}"
    creed = page.locator(".creed-card")
    assert creed.count() == 3, f"{label}: expected 3 creed cards, got {creed.count()}"

    forbes = page.locator(f"a[href='{FORBES_FOUNDER_ARTICLE_URL}']")
    assert forbes.count() == 1, f"{label}: expected exactly one Forbes link"
    assert forbes.get_attribute("target") == "_blank", (
        f"{label}: Forbes link must open in a new tab"
    )
    rel = (forbes.get_attribute("rel") or "").split()
    assert set(rel) == {"noopener", "noreferrer"}, f"{label}: Forbes link rel={rel!r}"

    reading = page.locator(".further-reading-card")
    assert reading.count() == 1, f"{label}: missing .further-reading-card"
    assert reading.locator(f"a[href='{POST_13_ROUTE}']").count() == 1, (
        f"{label}: missing Post 13 link inside .further-reading-card"
    )
    assert reading.locator("a[href='/#early-access']").count() == 1, (
        f"{label}: missing /#early-access CTA inside .further-reading-card"
    )
    if page.locator("html").get_attribute("data-theme") == "light":
        code_color = page.locator(".creed-card code").first.evaluate(
            "el => window.getComputedStyle(el).color"
        )
        assert code_color == "rgb(23, 19, 16)", (
            f"{label}: light-theme .creed-card code must use v2 --text (#171310, 16.97:1), got {code_color!r}"
        )


def test_playwright_blog_docs_e2e_full_matrix(
    default_built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    from playwright.sync_api import sync_playwright

    manifest = json.loads((default_built_dist / "manifest.json").read_text(encoding="utf-8"))
    story_06 = next(p for p in manifest["posts"] if p["number"] == "06")
    story_first = manifest["posts"][0]
    story_second = manifest["posts"][1]

    admin_token = "e2e-643-2-token"
    webhook_secret = "e2e-ticker-hmac-secret"
    srv, base = _start_server(
        default_built_dist,
        tmp_path / "e2e_blog_docs.db",
        admin_token=admin_token,
        github_webhook_secret=webhook_secret,
        rate_limit_max=30,
    )
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                viewports = [
                    ("desktop", {"width": 1440, "height": 900}),
                    ("ipad", {"width": 1024, "height": 768}),
                    ("mobile", {"width": 390, "height": 844}),
                ]

                for vp_name, vp_size in viewports:
                    context = browser.new_context(viewport=vp_size)
                    page = context.new_page()
                    console_errors: list[str] = []
                    page_errors: list[str] = []
                    bad_responses: list[str] = []

                    page.on(
                        "console",
                        lambda msg: console_errors.append(msg.text)
                        if msg.type == "error"
                        else None,
                    )
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on(
                        "response",
                        lambda resp: bad_responses.append(f"{resp.status} {resp.url}")
                        if resp.status >= 400
                        else None,
                    )
                    page.on(
                        "requestfailed",
                        lambda req: (
                            None
                            if req.url.endswith("/api/ticker/stream")
                            and req.failure in (None, "net::ERR_ABORTED", "net::ERR_FAILED")
                            else bad_responses.append(f"FAILED {req.url} ({req.failure})")
                        ),
                    )

                    # 0. Landing page live commit ticker in BOTH Dark and Light themes (`wp-643.32`)
                    page.goto(f"{base}/", wait_until="networkidle")
                    assert page.locator("html").get_attribute("data-theme") == "dark"
                    ticker = page.locator("#commit-ticker")
                    assert ticker.count() == 1
                    assert ticker.is_visible()
                    assert page.locator(".ticker-digit").count() >= 3
                    ship_text = page.locator("[data-ticker-last-ship-el]").inner_text().strip()
                    assert ship_text and ship_text != "recently"
                    _assert_no_broken_images_or_overflow(page, f"{vp_name}-home-ticker-dark")

                    page.click("[data-theme-toggle]")
                    assert page.locator("html").get_attribute("data-theme") == "light"
                    _assert_no_broken_images_or_overflow(page, f"{vp_name}-home-ticker-light")
                    page.click("[data-theme-toggle]")
                    assert page.locator("html").get_attribute("data-theme") == "dark"

                    # 1. Blog post with hero JPG + SVG diagram in BOTH Dark and Light themes
                    page.goto(f"{base}{story_06['route']}", wait_until="networkidle")
                    assert page.locator("html").get_attribute("data-theme") == "dark"
                    _assert_no_broken_images_or_overflow(page, f"{vp_name}-blog-dark")

                    # Verify SVG diagram is rendered with real dimensions
                    svg_box = page.locator("figure.diagram-figure img").first.bounding_box()
                    assert svg_box is not None and svg_box["width"] > 200 and svg_box["height"] > 80

                    # Verify TOC behavior: sticky & open on desktop, collapsible on iPad/mobile
                    toc = page.locator("details[data-toc]")
                    assert toc.count() == 1
                    if vp_name == "desktop":
                        assert toc.get_attribute("open") is not None
                        toc_pos = page.locator(".toc-aside").evaluate(
                            "el => window.getComputedStyle(el).position"
                        )
                        assert toc_pos == "sticky"
                    else:
                        assert toc.get_attribute("open") is None
                        toc.locator("summary").click()
                        assert toc.get_attribute("open") is not None
                        assert toc.locator(".toc-list a").count() >= 3

                    # Toggle to Light theme & re-check diagrams + overflow
                    page.click("[data-theme-toggle]")
                    assert page.locator("html").get_attribute("data-theme") == "light"
                    _assert_no_broken_images_or_overflow(page, f"{vp_name}-blog-light")
                    svg_box_light = page.locator("figure.diagram-figure img").first.bounding_box()
                    assert svg_box_light is not None and svg_box_light["width"] > 200

                    # 2. Docs page with copyable code block + chapters sidebar + TOC
                    page.goto(f"{base}/docs/getting-started", wait_until="networkidle")
                    assert page.locator("html").get_attribute("data-theme") == "light"
                    _assert_no_broken_images_or_overflow(page, f"{vp_name}-docs-light")
                    pre_code_color = page.locator(".prose pre code").first.evaluate(
                        "el => window.getComputedStyle(el).color"
                    )
                    assert pre_code_color == "rgb(243, 236, 228)", (
                        f"{vp_name}-docs-light: fenced code block must keep light text on #14120f, got {pre_code_color!r}"
                    )

                    copy_btn = page.locator("[data-copy-code]").first
                    assert copy_btn.count() == 1
                    copy_btn.click()
                    page.wait_for_function(
                        "() => document.querySelector('[data-copy-code]').classList.contains('is-copied')",
                        timeout=3000,
                    )
                    assert copy_btn.inner_text().strip() == "Copied!"

                    # Verify Mermaid-compiled inline SVG diagrams render cleanly (flowchart + sequence)
                    page.goto(f"{base}/docs/the-pack-model", wait_until="networkidle")
                    _assert_no_broken_images_or_overflow(page, f"{vp_name}-mermaid-light")
                    mmd_svgs = page.locator("figure.mermaid-figure svg")
                    assert mmd_svgs.count() == 2
                    for m_idx in range(2):
                        box = mmd_svgs.nth(m_idx).bounding_box()
                        assert box is not None and box["width"] > 200 and box["height"] > 100

                    # 2b. /founder origin story in BOTH Dark and Warm Parchment Light themes.
                    # The theme persists across navigations, so normalise to Dark first and
                    # leave the page in Light for the desktop block below.
                    page.goto(f"{base}/founder", wait_until="networkidle")
                    if page.locator("html").get_attribute("data-theme") != "dark":
                        page.click("[data-theme-toggle]")
                    assert page.locator("html").get_attribute("data-theme") == "dark"
                    _assert_no_broken_images_or_overflow(page, f"{vp_name}-founder-dark")
                    _assert_founder_page_contract(page, f"{vp_name}-founder-dark")

                    page.click("[data-theme-toggle]")
                    assert page.locator("html").get_attribute("data-theme") == "light"
                    _assert_no_broken_images_or_overflow(page, f"{vp_name}-founder-light")
                    _assert_founder_page_contract(page, f"{vp_name}-founder-light")

                    # 3. Interactive client-side instant search & prev/next nav + waitlist (desktop)
                    if vp_name == "desktop":
                        # Switch back to Dark theme on /blog
                        page.goto(f"{base}/blog", wait_until="networkidle")
                        page.click("[data-theme-toggle]")
                        assert page.locator("html").get_attribute("data-theme") == "dark"
                        assert page.locator(".story-card").count() == EXPECTED_POST_COUNT
                        _assert_no_broken_images_or_overflow(page, "desktop-blog-index")

                        # /blog renders Story 23 first and sorts cards newest-first per section
                        first_cat = page.locator(".story-card .story-cat").first.inner_text()
                        assert first_cat.startswith("23 ·"), (
                            f"Expected Story 23 as the first /blog card, got {first_cat!r}"
                        )
                        section_cards = page.evaluate(
                            """() => Array.from(document.querySelectorAll('[data-filter-section]')).map(sec => ({
                                key: sec.getAttribute('data-filter-section'),
                                cards: Array.from(sec.querySelectorAll('.story-card')).map(card => ({
                                    cat: (card.querySelector('.story-cat') || {}).textContent || '',
                                    date: (card.querySelector('.story-date') || {}).getAttribute('datetime') || '',
                                })),
                            }))"""
                        )
                        assert len(section_cards) == 3
                        section_top_keys: list[tuple[str, int, str]] = []
                        for sec in section_cards:
                            card_keys: list[tuple[str, int, str]] = []
                            for c in sec["cards"]:
                                m = re.match(r"^(\d+)\s*·", c["cat"].strip())
                                assert m, f"Unexpected story-cat text in {sec['key']}: {c['cat']!r}"
                                card_keys.append((c["date"], int(m.group(1)), m.group(1)))
                            assert card_keys == sorted(card_keys, reverse=True), (
                                f"Section {sec['key']!r} not sorted newest-first: {card_keys}"
                            )
                            section_top_keys.append(card_keys[0])
                        assert section_top_keys == sorted(section_top_keys, reverse=True), (
                            f"Blog sections not sorted newest-first: {section_top_keys}"
                        )

                        # Instant search across blog & docs
                        search_input = page.locator("[data-site-search]")
                        search_input.fill("RTX 5090")
                        results_panel = page.locator("[data-search-results]")
                        results_panel.wait_for(state="visible", timeout=5000)
                        page.wait_for_function(
                            "() => document.querySelectorAll('[data-search-results] .search-result-item').length >= 1",
                            timeout=5000,
                        )
                        result_hrefs = page.locator(
                            "[data-search-results] .search-result-item"
                        ).evaluate_all("els => els.map(e => e.getAttribute('href'))")
                        assert story_06["route"] in result_hrefs
                        assert POST_14_ROUTE in result_hrefs

                        # Clear search restores the full story catalog
                        page.click("[data-search-clear]")
                        assert page.locator("[data-search-results]").is_hidden()
                        assert page.locator(".story-card:visible").count() == EXPECTED_POST_COUNT

                        # Series filter pill filters cleanly
                        page.locator("[data-filter-pill]").nth(1).click()
                        visible_after_filter = page.locator(".story-card:visible").count()
                        assert 1 <= visible_after_filter < EXPECTED_POST_COUNT
                        page.locator('[data-filter-pill="all"]').click()
                        assert page.locator(".story-card:visible").count() == EXPECTED_POST_COUNT

                        # /founder surfaces in instant search with its Page · Founder badge
                        page.locator("[data-site-search]").fill("Spinnaker")
                        page.wait_for_function(
                            "() => Array.from(document.querySelectorAll("
                            "'[data-search-results] .search-result-item'))"
                            ".some(e => e.getAttribute('href') === '/founder')",
                            timeout=5000,
                        )
                        founder_result = page.locator(
                            "[data-search-results] .search-result-item[href='/founder']"
                        )
                        assert founder_result.count() == 1, (
                            "Spinnaker search must surface the /founder page"
                        )
                        # The badge is CSS-uppercased, so compare case-insensitively
                        badge_text = founder_result.locator(".search-result-badge").inner_text()
                        assert "page · founder" in badge_text.lower(), (
                            f"Expected a 'Page · Founder' badge, got {badge_text!r}"
                        )
                        page.click("[data-search-clear]")
                        assert page.locator("[data-search-results]").is_hidden()

                        # Docs index search works too
                        page.goto(f"{base}/docs", wait_until="networkidle")
                        assert page.locator(".doc-card").count() == 11
                        page.locator("[data-site-search]").fill("Harness Architecture")
                        page.wait_for_function(
                            "() => document.querySelectorAll('[data-search-results] .search-result-item').length >= 1",
                            timeout=5000,
                        )
                        doc_results = page.locator(
                            "[data-search-results] .search-result-item"
                        ).evaluate_all("els => els.map(e => e.getAttribute('href'))")
                        assert "/docs/harness-architecture" in doc_results

                        # Blog prev/next story navigation
                        page.goto(f"{base}{story_first['route']}", wait_until="networkidle")
                        next_link = page.locator(".article-nav-link").nth(1)
                        assert next_link.get_attribute("href") == story_second["route"]
                        next_link.click()
                        page.wait_for_url(f"**{story_second['route']}")
                        prev_link = page.locator(".article-nav-link").nth(0)
                        assert prev_link.get_attribute("href") == story_first["route"]
                        prev_link.click()
                        page.wait_for_url(f"**{story_first['route']}")

                        # Landing page live waitlist submission + real-time commit ticker SSE update
                        page.goto(f"{base}/", wait_until="networkidle")
                        page.wait_for_function(
                            "() => document.getElementById('commit-ticker').getAttribute('data-ticker-transport') === 'sse'",
                            timeout=5000,
                        )
                        before_count = int(
                            page.locator("#commit-ticker").get_attribute("data-ticker-count") or "0"
                        )
                        push_body = json.dumps(
                            {
                                "ref": "refs/heads/main",
                                "after": "1234567890abcdef1234567890abcdef12345678",
                                "commits": [
                                    {"id": "1111", "message": "should not leak"},
                                    {"id": "2222", "message": "should not leak"},
                                    {"id": "3333", "message": "should not leak"},
                                ],
                            }
                        ).encode("utf-8")
                        sig = (
                            "sha256="
                            + hmac.new(
                                webhook_secret.encode("utf-8"), push_body, hashlib.sha256
                            ).hexdigest()
                        )
                        req = urllib.request.Request(
                            f"{base}/api/github/push-webhook",
                            data=push_body,
                            headers={
                                "Content-Type": "application/json",
                                "X-GitHub-Event": "push",
                                "X-Hub-Signature-256": sig,
                            },
                            method="POST",
                        )
                        with urllib.request.urlopen(req, timeout=5) as resp:
                            assert resp.status == 200
                        expected_count = before_count + 3
                        page.wait_for_function(
                            f"() => document.getElementById('commit-ticker').getAttribute('data-ticker-count') === '{expected_count}'",
                            timeout=5000,
                        )
                        delta_badge = page.locator("[data-ticker-delta]")
                        assert delta_badge.is_visible()
                        assert "+3 SHIPPED" in delta_badge.inner_text()
                        assert page.locator("#commit-ticker").evaluate(
                            "el => el.classList.contains('is-flaring')"
                        ) or page.locator(".ticker-digit.is-rolling").count() >= 1

                        page.fill("#wl-email", "reader@wolfepack.dev")
                        page.fill("#wl-role", "Principal Engineer")
                        page.fill("#wl-stack", "Claude Code + Mac Studio")
                        page.click("#waitlist-form button[type='submit']")
                        page.wait_for_function(
                            "() => document.getElementById('waitlist-status').classList.contains('is-success')",
                            timeout=5000,
                        )

                        # Reading Index inside #early-access links cleanly through to /founder
                        founder_cta = page.locator(
                            "#early-access .reading-index a.reading-row[href='/founder']"
                        )
                        assert founder_cta.count() == 1, (
                            "Landing page must expose one Founder CTA in the Reading Index"
                        )
                        founder_cta.scroll_into_view_if_needed()
                        founder_cta.click()
                        page.wait_for_load_state("networkidle")
                        assert page.url.rstrip("/").endswith("/founder"), page.url
                        _assert_founder_page_contract(page, "desktop-founder-via-reading-index")

                    assert console_errors == [], f"{vp_name}: console errors: {console_errors}"
                    assert page_errors == [], f"{vp_name}: page errors: {page_errors}"
                    assert bad_responses == [], f"{vp_name}: HTTP >=400 / failed: {bad_responses}"
                    context.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
