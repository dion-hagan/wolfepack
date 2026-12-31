"""Hermetic tests for the Plugins docs section (wp-3qi.17).

Covers:
  - `docs/wiki/_Sidebar.md`: the **Plugins** group sits directly above
    **Advanced Deep Dive** and links both new pages (which exist on disk).
  - `docs/wiki/Plugins-Overview.md`: every one of the 18 registered contracts
    (with its registry version) and all 14 v1 UI slots from
    `packages/wolfeden/core-contracts.json` are documented.
  - `site/build.py`: the full site compiles cleanly into a temp dist dir with
    `/docs/plugins-overview` and `/docs/building-and-upstreaming-plugins`
    published, cross-linked, and zero unresolved wiki links (a clean compile
    means `_verify_output` found no broken internal routes, missing assets,
    or forbidden GitHub leaks).
  - In-app guide sync: `packages/wolfeden/guide.html` carries the
    `#feature/plugins` page (`page-feature-plugins`) with TOC + home-grid
    entries and 14-page counts, `js/guide-app.js` registers the route in
    PAGES (before the glossary so chapter nav stays ordered), and the JS
    passes `node --check`.
  - Copy hygiene: both new wiki docs pass `scripts/check-generic-copy.py`
    rules (scanned directly via `scan_text` since `docs/wiki/` is excluded
    from the CLI scan roots) and carry no `$0` cost claims.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import shutil
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
SITE_DIR = REPO_ROOT / "site"
GUIDE_HTML_PATH = REPO_ROOT / "packages" / "wolfeden" / "guide.html"
GUIDE_APP_JS_PATH = REPO_ROOT / "packages" / "wolfeden" / "js" / "guide-app.js"
CORE_CONTRACTS_PATH = REPO_ROOT / "packages" / "wolfeden" / "core-contracts.json"

SIDEBAR_PATH = WIKI_DIR / "_Sidebar.md"
OVERVIEW_PATH = WIKI_DIR / "Plugins-Overview.md"
BUILDING_PATH = WIKI_DIR / "Building-and-Upstreaming-Plugins.md"

OVERVIEW_ROUTE = "/docs/plugins-overview"
BUILDING_ROUTE = "/docs/building-and-upstreaming-plugins"


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wp3qi17_site_build", SITE_DIR / "build.py")
generic_copy = _load_module("wp3qi17_check_generic_copy", REPO_ROOT / "scripts" / "check-generic-copy.py")


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8")


def _contracts() -> dict[str, Any]:
    return json.loads(_read(CORE_CONTRACTS_PATH))


# --- Sidebar ------------------------------------------------------------------


def test_sidebar_plugins_group_position_and_links() -> None:
    sidebar = _read(SIDEBAR_PATH)
    plugins_idx = sidebar.index("**Plugins**")
    deep_dive_idx = sidebar.index("**Advanced Deep Dive**")
    assert plugins_idx < deep_dive_idx, "Plugins group must sit above Advanced Deep Dive"

    block = sidebar[plugins_idx:deep_dive_idx]
    assert "- [Plugins Overview & Contract Catalog](Plugins-Overview)" in block
    assert "- [Building & Upstreaming Plugins (Desktop to OSS PR)](Building-and-Upstreaming-Plugins)" in block
    # The group holds exactly the two new links.
    link_lines = [ln for ln in block.splitlines() if ln.strip().startswith("- [")]
    assert len(link_lines) == 2, f"Plugins group must have exactly 2 links, got {link_lines}"

    assert OVERVIEW_PATH.is_file(), "Plugins-Overview.md must exist"
    assert BUILDING_PATH.is_file(), "Building-and-Upstreaming-Plugins.md must exist"


# --- Catalog coverage ---------------------------------------------------------


def test_all_19_contracts_documented_with_versions() -> None:
    contracts = _contracts()["contracts"]
    assert len(contracts) == 19, "core-contracts.json registry drifted from the documented count"
    overview = _read(OVERVIEW_PATH)
    for name, version in contracts.items():
        pattern = rf"`{re.escape(name)}`\s*\|\s*{re.escape(version)}"
        assert re.search(pattern, overview), (
            f"contract {name!r} @ {version} is not documented (with matching version) in Plugins-Overview.md"
        )


def test_all_14_ui_slots_documented() -> None:
    slots = _contracts()["v1UiSlots"]
    assert len(slots) == 14, "v1UiSlots registry drifted from the documented count"
    overview = _read(OVERVIEW_PATH)
    for name, meta in slots.items():
        assert name in overview, f"UI slot {name!r} is not documented in Plugins-Overview.md"
        assert meta["backingModule"] in overview, (
            f"backing module {meta['backingModule']!r} for slot {name!r} is not documented"
        )
    # The exclusive slot contract is called out explicitly.
    assert "Exclusive" in overview


def test_guardrails_documented() -> None:
    registry = _contracts()
    overview = _read(OVERVIEW_PATH)
    for prefix in registry["reservedRoutePrefixes"]:
        assert prefix in overview, f"reserved route prefix {prefix!r} not documented"
    for banned in registry["bannedL4Paths"]:
        assert banned in overview, f"banned L4 path {banned!r} not documented"
    assert str(registry["l4MaxTtlReleases"]) in overview, "L4 TTL (3 releases) not documented"
    assert "READY" in overview and "NEEDS_MIGRATION" in overview and "QUARANTINED" in overview
    assert "--safe-mode" in overview


# --- Site build ---------------------------------------------------------------


def test_site_build_publishes_both_plugin_docs(tmp_path: pathlib.Path) -> None:
    result = site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=SITE_DIR / "static",
        out_dir=tmp_path,
    )
    # A clean compile means _verify_output passed: zero broken internal links,
    # zero missing assets, zero forbidden GitHub leaks.
    assert len(result.docs) == 11

    overview_page = tmp_path / "docs" / "plugins-overview" / "index.html"
    building_page = tmp_path / "docs" / "building-and-upstreaming-plugins" / "index.html"
    assert overview_page.is_file(), f"{OVERVIEW_ROUTE} was not published"
    assert building_page.is_file(), f"{BUILDING_ROUTE} was not published"

    manifest = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["counts"]["docs"] == 11

    overview_html = _read(overview_page)
    building_html = _read(building_page)

    # Cross-links between the two new pages resolve to absolute site routes.
    assert f'href="{BUILDING_ROUTE}"' in overview_html
    assert f'href="{OVERVIEW_ROUTE}"' in building_html

    # No wiki link was left unresolved (relative hrefs would be site-broken).
    for page_html in (overview_html, building_html):
        unresolved = [
            href
            for href in re.findall(r'href="([^"]+)"', page_html)
            if not href.startswith(("/", "#", "http://", "https://", "mailto:"))
        ]
        assert unresolved == [], f"unresolved wiki links in rendered doc page: {unresolved}"

    # The 18-contract catalog table survived rendering.
    for name in _contracts()["contracts"]:
        assert name in overview_html, f"contract {name!r} missing from the rendered doc page"


# --- In-app guide sync --------------------------------------------------------


def test_guide_html_registers_plugins_page() -> None:
    guide = _read(GUIDE_HTML_PATH)
    assert 'id="page-feature-plugins"' in guide
    assert 'data-page="feature/plugins"' in guide
    # TOC rail + home quick-links grid both point at the route.
    assert guide.count('href="#feature/plugins"') >= 2
    assert 'data-route="feature/plugins"' in guide
    # Page order: plugins (11) comes before the glossary reference pages.
    assert guide.index("page-feature-plugins") < guide.index("page-glossary")
    # 14-page counts everywhere the old 13 was hardcoded.
    assert "14-Page Living Product Guide" in guide
    assert "Search all 14 pages" in guide
    assert "1 / 14" in guide
    assert "13-Page" not in guide
    assert "Search all 13 pages" not in guide
    assert "1 / 13" not in guide
    # The guide page carries the full contract catalog.
    assert "19 Contracts" in guide
    for name in _contracts()["contracts"]:
        assert name in guide, f"contract {name!r} missing from the guide plugins page"
    for name in _contracts()["v1UiSlots"]:
        encoded = name.replace("<", "&lt;").replace(">", "&gt;")
        assert name in guide or encoded in guide, f"slot {name!r} missing from the guide plugins page"


def test_guide_app_js_registers_plugins_route() -> None:
    js = _read(GUIDE_APP_JS_PATH)
    assert 'route: "feature/plugins"' in js
    assert 'shortTitle: "Plugins"' in js
    assert "14-Page" in js
    # PAGES order drives breadcrumb/chapter-nav numbering: plugins before glossary.
    assert js.index('route: "feature/plugins"') < js.index('route: "glossary"')


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available for syntax check")
def test_guide_app_js_passes_node_check() -> None:
    proc = subprocess.run(
        ["node", "--check", str(GUIDE_APP_JS_PATH)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"node --check failed:\n{proc.stderr}"


# --- Copy hygiene -------------------------------------------------------------


@pytest.mark.parametrize("doc_path", [OVERVIEW_PATH, BUILDING_PATH], ids=lambda p: p.name)
def test_plugin_docs_pass_generic_copy_rules(doc_path: pathlib.Path) -> None:
    rel = doc_path.relative_to(REPO_ROOT).as_posix()
    violations = generic_copy.scan_text(rel, _read(doc_path))
    assert violations == [], f"generic-copy violations in {rel}: {violations}"


@pytest.mark.parametrize("doc_path", [OVERVIEW_PATH, BUILDING_PATH], ids=lambda p: p.name)
def test_plugin_docs_have_no_dollar_zero_cost_claims(doc_path: pathlib.Path) -> None:
    # Local-electricity "$0" claims are banned in public copy; the docs phrase
    # free local inference as "free local" / "zero API fees" instead.
    assert "$0" not in _read(doc_path), f"{doc_path.name} must not carry $0 cost claims"