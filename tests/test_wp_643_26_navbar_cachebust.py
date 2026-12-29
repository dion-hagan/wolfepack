"""Regression tests for wp-643.26 (Bridge brg_6074ce2049, Initiative wp-643).

Covers:
  1. Content-hash cache busting: every rendered HTML page emits
     `/static/styles.css?v=<sha256[:12]>`, `/static/app.js?v=<hash>` and
     `/static/theme-init.js?v=<hash>` (plus `/static/concepts.js?v=<hash>` on
     interactive concept pages) matching the real SHA-256 prefix of each source
     file — and no bare (unhashed) `/static/*.css|*.js` reference survives.
  2. `site/server.py` serves those exact `?v=` URLs with HTTP 200, the right
     Content-Type and byte-identical bodies (`urlsplit` strips the query string
     before static resolution); stale/unknown hashes still resolve, and the
     `max-age=86400` static cache header is unchanged.
  3. Nav-label contract: the top nav keeps `href="/blog"` with the tightened
     "Blog" label (and all 7 hrefs), while the footer keeps the full
     "Engineering Blog" label.
  4. Live hermetic Playwright Chromium across 1440/1280/1200/1181/1180/1100/
     1024/820/768/390px on `/`: zero `.site-header` horizontal overflow, every
     visible nav link + CTA strictly single-line (height <= 44), desktop nav
     links all share one row (same `top` within 4px), no header child overlaps
     another (`a.right <= b.left + 1`), and at <= 1180px the hamburger is
     visible on the right and opens/closes `.site-nav.is-open` cleanly.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import pathlib
import re
import sys
import threading
import urllib.error
import urllib.request
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
STATIC_DIR = SITE_DIR / "static"

# Distinct module names so this file never collides with the shared
# `wolfepack_site_build` / `wolfepack_site_server` registrations of the other
# website test modules when pytest imports them in one session.


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wolfepack_site_build_643_26", SITE_DIR / "build.py")
site_server = _load_module("wolfepack_site_server_643_26", SITE_DIR / "server.py")

from tests._isolation import launch_chromium_hermetic  # noqa: E402

# wp-643.26: the hamburger breakpoint moved 1024px -> 1180px; the desktop nav
# must sit on ONE crisp line at every width above it.
HAMBURGER_MAX_WIDTH = 1180
VIEWPORT_WIDTHS = [1440, 1280, 1200, 1181, 1180, 1100, 1024, 820, 768, 390]
SINGLE_LINE_MAX_HEIGHT = 44.0
HASH_LEN = site_build._STATIC_ASSET_HASH_LEN
HASHED_ASSETS = ("styles.css", "app.js", "theme-init.js")


def _expected_hash(name: str) -> str:
    data = (STATIC_DIR / name).read_bytes()
    return hashlib.sha256(data).hexdigest()[:HASH_LEN]


@pytest.fixture(scope="module")
def built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wolfepack_site_643_26")
    result = site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=STATIC_DIR,
        out_dir=out_dir,
    )
    assert result.pages_written >= 40
    return out_dir


def _start_server(
    dist_dir: pathlib.Path, db_path: pathlib.Path
) -> tuple[Any, str]:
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


def _http_request(
    url: str, *, method: str = "GET"
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read()
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        return err.code, hdrs, err.read()


def _page_html_files(built_dist: pathlib.Path, manifest: dict[str, Any]) -> list[pathlib.Path]:
    """Every rendered HTML page: core routes, one blog post, one concept of each kind, 404."""
    posts = manifest["posts"]
    concepts = manifest["concepts"]
    interactive = next(c for c in concepts if c["visual_kind"] == "interactive")
    editorial = next(c for c in concepts if c["visual_kind"] != "interactive")
    rels = [
        "index.html",
        "404.html",
        "blog/index.html",
        f"blog/{posts[0]['slug']}/index.html",
        "docs/index.html",
        "docs/concepts/index.html",
        f"docs/concepts/{interactive['slug']}/index.html",
        f"docs/concepts/{editorial['slug']}/index.html",
        "founder/index.html",
    ]
    files = [built_dist / rel for rel in rels]
    missing = [str(f.relative_to(built_dist)) for f in files if not f.is_file()]
    assert missing == [], f"built pages missing from dist: {missing}"
    return files


# ---------------------------------------------------------------------------
# 1. Content-hash ?v= cache busting in the built HTML
# ---------------------------------------------------------------------------


def test_built_pages_emit_content_hash_cache_busted_static_urls(built_dist: pathlib.Path) -> None:
    manifest = json.loads((built_dist / "manifest.json").read_text(encoding="utf-8"))
    expected = {name: _expected_hash(name) for name in (*HASHED_ASSETS, "concepts.js")}
    for name, digest in expected.items():
        assert re.fullmatch(r"[0-9a-f]{12}", digest), f"{name} hash is not 12 hex chars: {digest!r}"
        # The served copy must be byte-identical to the hashed source file.
        assert (built_dist / "static" / name).read_bytes() == (STATIC_DIR / name).read_bytes(), (
            f"dist/static/{name} drifted from site/static/{name}"
        )

    interactive = next(c for c in manifest["concepts"] if c["visual_kind"] == "interactive")
    editorial = next(c for c in manifest["concepts"] if c["visual_kind"] != "interactive")

    for page in _page_html_files(built_dist, manifest):
        html_text = page.read_text(encoding="utf-8")
        rel = page.relative_to(built_dist).as_posix()
        for name in HASHED_ASSETS:
            assert f'/static/{name}?v={expected[name]}"' in html_text, (
                f"{rel}: missing cache-busted /static/{name}?v={expected[name]}"
            )
            # No bare (stale-cacheable) reference may survive anywhere.
            assert f'/static/{name}"' not in html_text, (
                f"{rel}: bare /static/{name} reference without ?v= hash"
            )
        is_interactive_page = f"docs/concepts/{interactive['slug']}/index.html" == rel
        if is_interactive_page:
            assert f'/static/concepts.js?v={expected["concepts.js"]}"' in html_text, (
                f"{rel}: missing cache-busted concepts.js"
            )
            assert '/static/concepts.js"' not in html_text, f"{rel}: bare concepts.js reference"
        elif rel != "docs/concepts/index.html":
            assert "concepts.js" not in html_text, f"{rel}: unexpected concepts.js reference"


# ---------------------------------------------------------------------------
# 2. site/server.py serves the ?v= URLs (query strings stripped by urlsplit)
# ---------------------------------------------------------------------------


def test_server_serves_query_string_static_urls_with_200_and_exact_bytes(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    srv, base = _start_server(built_dist, tmp_path / "waitlist_643_26.db")
    try:
        for name in (*HASHED_ASSETS, "concepts.js"):
            digest = _expected_hash(name)
            url = f"{base}/static/{name}?v={digest}"
            st, hdrs, body = _http_request(url)
            assert st == 200, f"{url} -> {st}"
            content_type = hdrs.get("content-type", "")
            if name.endswith(".css"):
                assert content_type.startswith("text/css"), content_type
            else:
                assert "javascript" in content_type, content_type
            assert body == (STATIC_DIR / name).read_bytes(), f"{url} body drifted from source"
            assert "max-age=" in hdrs.get("cache-control", ""), (
                f"{url}: static cache header lost: {hdrs.get('cache-control')!r}"
            )
            # HEAD works too, and a stale/unknown hash still resolves (query ignored).
            st_head, _, _ = _http_request(url, method="HEAD")
            assert st_head == 200, f"HEAD {url} -> {st_head}"
        st_stale, _, body_stale = _http_request(f"{base}/static/styles.css?v=000000000000")
        assert st_stale == 200, f"stale ?v= URL must still resolve: {st_stale}"
        assert body_stale == (STATIC_DIR / "styles.css").read_bytes()
        # Unknown asset paths still 404 cleanly with the query string attached.
        st_404, _, _ = _http_request(f"{base}/static/nope.js?v=abc123")
        assert st_404 == 404, f"unknown static path -> {st_404}"
    finally:
        srv.shutdown()
        srv.server_close()


# ---------------------------------------------------------------------------
# 3. Nav-label contract: tightened top nav, full footer label
# ---------------------------------------------------------------------------


def test_top_nav_uses_tight_blog_label_while_footer_keeps_engineering_blog(
    built_dist: pathlib.Path,
) -> None:
    index_html = (built_dist / "index.html").read_text(encoding="utf-8")
    header_html = index_html[
        index_html.index('<header class="site-header"') : index_html.index("</header>")
    ]
    footer_html = index_html[
        index_html.index('<footer class="site-footer"') : index_html.index("</footer>")
    ]
    # All 7 nav hrefs survive the label tightening.
    for href in ("/", "/#benchmarks", "/#architecture", "/blog", "/docs", "/docs/concepts", "/founder"):
        assert f'href="{href}"' in header_html, f"header nav lost href={href}"
    assert re.search(r'<a href="/blog"[^>]*>Blog</a>', header_html), (
        "top nav must use the tightened 'Blog' label for /blog"
    )
    assert "Engineering Blog" not in header_html, (
        "top nav must not carry the long 'Engineering Blog' label"
    )
    assert "Engineering Blog" in footer_html, "footer must keep the full 'Engineering Blog' label"


# ---------------------------------------------------------------------------
# 4. Live Playwright matrix: one crisp header line at every width
# ---------------------------------------------------------------------------

_HEADER_MEASURE_JS = """() => {
    const header = document.querySelector('.site-header');
    const inner = document.querySelector('.header-inner');
    const nav = document.getElementById('primary-nav');
    const vis = (el) => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        return r.width > 0 && r.height > 0 && cs.display !== 'none' && cs.visibility !== 'hidden';
    };
    const rect = (el) => {
        const r = el.getBoundingClientRect();
        return { left: r.left, right: r.right, top: r.top, height: r.height };
    };
    const leafItems = [];
    const brand = inner.querySelector('.brand');
    if (vis(brand)) leafItems.push({ tag: 'brand', ...rect(brand) });
    const navVisible = vis(nav);
    const navLinks = [];
    if (navVisible) {
        for (const a of nav.querySelectorAll('a')) {
            if (vis(a)) navLinks.push({ tag: `nav:${a.textContent.trim()}`, ...rect(a) });
        }
    }
    const actions = inner.querySelector('.header-actions');
    for (const el of actions.children) {
        if (vis(el)) leafItems.push({ tag: el.className, ...rect(el) });
    }
    const cta = inner.querySelector('.header-cta');
    const toggle = inner.querySelector('.nav-toggle');
    return {
        headerScrollWidth: header.scrollWidth,
        headerClientWidth: header.clientWidth,
        docOverflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        leafItems,
        navVisible,
        navLinks,
        navOpen: nav.classList.contains('is-open'),
        navRect: navVisible ? rect(nav) : null,
        headerRect: rect(header),
        ctaVisible: vis(cta),
        ctaHeight: cta ? cta.getBoundingClientRect().height : 0,
        toggleVisible: vis(toggle),
        toggleRect: toggle ? rect(toggle) : null,
        toggleExpanded: toggle ? toggle.getAttribute('aria-expanded') : null,
    };
}"""


def _assert_header_contract(m: dict[str, Any], width: int) -> None:
    label = f"width={width}px"
    # Zero horizontal overflow: header box and whole document.
    assert m["headerScrollWidth"] <= m["headerClientWidth"] + 1, (
        f"{label}: .site-header overflows ({m['headerScrollWidth']} > {m['headerClientWidth']})"
    )
    assert m["docOverflow"] <= 1, f"{label}: page horizontal overflow {m['docOverflow']}px"

    # Every visible leaf header item stays strictly single-line.
    for item in m["leafItems"]:
        if item["tag"].startswith("nav:") or "header-cta" in item["tag"]:
            assert item["height"] <= SINGLE_LINE_MAX_HEIGHT, (
                f"{label}: {item['tag']} wrapped to multiple lines (height {item['height']})"
            )
    if m["ctaVisible"]:
        assert m["ctaHeight"] <= SINGLE_LINE_MAX_HEIGHT, (
            f"{label}: .header-cta height {m['ctaHeight']} > {SINGLE_LINE_MAX_HEIGHT}"
        )

    # No header child overlaps another horizontally.
    items = m["leafItems"] + m["navLinks"]
    for i, a in enumerate(items):
        for b in items[i + 1 :]:
            assert a["right"] <= b["left"] + 1 or b["right"] <= a["left"] + 1, (
                f"{label}: header items overlap: {a['tag']} [{a['left']:.1f},{a['right']:.1f}] "
                f"vs {b['tag']} [{b['left']:.1f},{b['right']:.1f}]"
            )

    if width > HAMBURGER_MAX_WIDTH:
        # Desktop: 7 nav links on ONE row (same top within 4px), each single-line.
        assert m["navVisible"], f"{label}: desktop nav hidden above {HAMBURGER_MAX_WIDTH}px"
        assert len(m["navLinks"]) == 7, f"{label}: expected 7 nav links, got {len(m['navLinks'])}"
        tops = [lnk["top"] for lnk in m["navLinks"]]
        assert max(tops) - min(tops) <= 4, (
            f"{label}: nav links wrap onto multiple rows (top spread {max(tops) - min(tops):.1f}px)"
        )
        for lnk in m["navLinks"]:
            assert lnk["height"] <= SINGLE_LINE_MAX_HEIGHT, (
                f"{label}: nav link {lnk['tag']} height {lnk['height']} > {SINGLE_LINE_MAX_HEIGHT}"
            )
    else:
        # Narrow: hamburger visible on the right; desktop nav collapsed away.
        assert m["toggleVisible"], f"{label}: .nav-toggle not visible at <= {HAMBURGER_MAX_WIDTH}px"
        assert not m["navVisible"], f"{label}: desktop nav should be collapsed at {width}px"
        rightmost = max(item["right"] for item in m["leafItems"])
        assert m["toggleRect"]["right"] >= rightmost - 1, (
            f"{label}: hamburger is not the rightmost header control"
        )


def test_playwright_navbar_single_line_and_hamburger_drawer_across_widths(
    built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    pw_api = pytest.importorskip("playwright.sync_api")

    srv, base = _start_server(built_dist, tmp_path / "e2e_643_26.db")
    try:
        with pw_api.sync_playwright() as p:
            browser = launch_chromium_hermetic(p, headless=True)
            try:
                for width in VIEWPORT_WIDTHS:
                    label = f"width={width}px"
                    context = browser.new_context(viewport={"width": width, "height": 900})
                    page = context.new_page()
                    bad_responses: list[str] = []
                    page.on(
                        "response",
                        lambda resp: bad_responses.append(f"{resp.status} {resp.url}")
                        if resp.status >= 400
                        else None,
                    )
                    page.on(
                        "requestfailed",
                        lambda req: bad_responses.append(f"FAILED {req.url}"),
                    )
                    try:
                        # The ?v= cache-busted CSS/JS must all resolve in a real browser.
                        page.goto(f"{base}/", wait_until="networkidle")
                        assert bad_responses == [], f"{label}: failed subresource loads: {bad_responses}"

                        measured = page.evaluate(_HEADER_MEASURE_JS)
                        _assert_header_contract(measured, width)

                        if width <= HAMBURGER_MAX_WIDTH:
                            # Hamburger drawer opens cleanly below the header, then closes.
                            page.click("[data-nav-toggle]")
                            page.wait_for_function(
                                "() => document.getElementById('primary-nav').classList.contains('is-open')"
                            )
                            opened = page.evaluate(_HEADER_MEASURE_JS)
                            assert opened["navVisible"], f"{label}: drawer did not open"
                            assert opened["navOpen"], f"{label}: .site-nav.is-open missing"
                            assert opened["toggleExpanded"] == "true", (
                                f"{label}: aria-expanded not 'true' when open"
                            )
                            assert opened["navRect"]["top"] >= opened["headerRect"]["top"] + 40, (
                                f"{label}: drawer not positioned below the header bar"
                            )
                            assert len(opened["navLinks"]) == 7, (
                                f"{label}: drawer must list all 7 nav links"
                            )
                            assert opened["docOverflow"] <= 1, (
                                f"{label}: open drawer causes horizontal overflow"
                            )
                            drawer_tops = [lnk["top"] for lnk in opened["navLinks"]]
                            assert all(
                                nxt > cur for cur, nxt in zip(drawer_tops, drawer_tops[1:])
                            ), f"{label}: drawer links not stacked in one column"
                            for lnk in opened["navLinks"]:
                                assert lnk["height"] <= SINGLE_LINE_MAX_HEIGHT, (
                                    f"{label}: drawer link {lnk['tag']} height "
                                    f"{lnk['height']} > {SINGLE_LINE_MAX_HEIGHT}"
                                )
                            page.click("[data-nav-toggle]")
                            page.wait_for_function(
                                "() => !document.getElementById('primary-nav').classList.contains('is-open')"
                            )
                            closed = page.evaluate(_HEADER_MEASURE_JS)
                            assert not closed["navVisible"], f"{label}: drawer did not close"
                            assert closed["toggleExpanded"] == "false", (
                                f"{label}: aria-expanded not 'false' when closed"
                            )
                    finally:
                        context.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()