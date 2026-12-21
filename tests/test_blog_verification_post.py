"""Validation tests for Post 15 (3-Layer Verification Layer Engineering Blog, `wp-3mo`).

Verifies:
  1. `scripts/publish-wiki.py`'s `validate_wiki_tree()` passes cleanly (zero broken links,
     valid SVG XML across all assets, LF-only line endings, zero secret/PII hits).
  2. Post 15 (`Measuring-the-Whole-Machine-A-Three-Layer-Verification-Suite.md`) exists,
     is UTF-8 without BOM and LF-only, references `blog-15-hero.jpg`,
     `blog-15-diagram.svg`, and `blog-15-harbor-diagram.svg`, is indexed in `Blog.md`
     and `_Sidebar.md`, and avoids private `_underscore` code trivia or forbidden leaks.
  3. Hero artwork `blog-15-hero.jpg` is a valid non-empty JPEG within editorial size bounds.
  4. Both Post 15 SVG diagrams parse cleanly as XML, use the dark-mode-safe `#181512`
     editorial card canvas, define `viewBox="0 0 900 ..."`, `role="img"`, and `aria-label`.
  5. `site/build.py` compiles Post 15 cleanly into `/blog/measuring-the-whole-machine-...`
     with its hero image, both SVG diagrams, canonical URL, TOC, and prev/next navigation.
"""

from __future__ import annotations

import importlib.util
import pathlib
import re
import sys
import xml.etree.ElementTree as ET
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
ASSETS_DIR = WIKI_DIR / "assets"
SITE_DIR = REPO_ROOT / "site"

POST_15_STEM = "Measuring-the-Whole-Machine-A-Three-Layer-Verification-Suite"
POST_15_FILE = WIKI_DIR / f"{POST_15_STEM}.md"
POST_15_ROUTE = "/blog/measuring-the-whole-machine-a-three-layer-verification-suite"
POST_15_HERO = ASSETS_DIR / "blog-15-hero.jpg"
POST_15_DIAGRAMS = (
    ASSETS_DIR / "blog-15-diagram.svg",
    ASSETS_DIR / "blog-15-harbor-diagram.svg",
)


def _load_module(name: str, path: pathlib.Path) -> Any:
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_publish_wiki_tree_validation_passes() -> None:
    publish_wiki = _load_module("wolfepack_publish_wiki", REPO_ROOT / "scripts" / "publish-wiki.py")
    errors = publish_wiki.validate_wiki_tree(WIKI_DIR)
    assert errors == [], f"publish-wiki validation errors: {errors}"


def test_post_15_markdown_editorial_and_wiring_contract() -> None:
    assert POST_15_FILE.is_file(), f"Missing Post 15 file: {POST_15_FILE}"
    raw_bytes = POST_15_FILE.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "Post 15 must be UTF-8 without BOM"
    assert b"\r\n" not in raw_bytes, "Post 15 must use LF line endings"

    text = raw_bytes.decode("utf-8")
    assert "assets/blog-15-hero.jpg" in text
    assert "assets/blog-15-diagram.svg" in text
    assert "assets/blog-15-harbor-diagram.svg" in text
    assert "Harbor `0.30.0`" in text or "Harbor 0.30.0" in text
    assert "Layer 1" in text and "Layer 2" in text and "Layer 3" in text
    assert "[Engineering Blog Index](Blog)" in text

    # Editorial hygiene: avoid dumping private _underscore helpers or raw commit SHAs
    assert not re.search(r"`_[a-zA-Z0-9_]+`", text), "Avoid private _underscore helper trivia in prose"

    # Story length stays in the crisp editorial reading range (~750-1350 prose words, excl. image alt/URLs)
    prose_only = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)
    prose_only = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", prose_only)
    words = len(re.findall(r"\b[\w'-]+\b", prose_only))
    assert 750 <= words <= 1350, f"Unexpected Post 15 prose word count: {words}"

    # Wired into Blog.md and _Sidebar.md under Post 15 (no collision with Post 14)
    blog_index = (WIKI_DIR / "Blog.md").read_text(encoding="utf-8")
    sidebar = (WIKI_DIR / "_Sidebar.md").read_text(encoding="utf-8")
    assert f"### 15 · [" in blog_index and f"]({POST_15_STEM})" in blog_index
    assert f"]({POST_15_STEM})" in sidebar


def test_post_15_hero_and_dark_mode_safe_svg_diagrams() -> None:
    assert POST_15_HERO.is_file(), f"Missing hero illustration: {POST_15_HERO}"
    hero_bytes = POST_15_HERO.read_bytes()
    assert hero_bytes[:2] == b"\xff\xd8", "Hero illustration must be a valid JPEG"
    assert 100_000 <= len(hero_bytes) <= 2_500_000, f"Unexpected hero JPEG size: {len(hero_bytes)}"

    for svg_path in POST_15_DIAGRAMS:
        assert svg_path.is_file(), f"Missing SVG diagram: {svg_path}"
        raw = svg_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {svg_path.name}"
        assert b"\r\n" not in raw, f"CRLF found in {svg_path.name}"

        tree = ET.parse(svg_path)
        root = tree.getroot()
        assert root.tag.endswith("svg")
        view_box = root.attrib.get("viewBox", "")
        assert view_box.startswith("0 0 900 "), f"Expected 900-wide viewBox in {svg_path.name}: {view_box}"
        assert root.attrib.get("role") == "img", f"Missing role='img' in {svg_path.name}"
        assert len(root.attrib.get("aria-label", "").strip()) >= 20, (
            f"Missing descriptive aria-label in {svg_path.name}"
        )

        svg_text = raw.decode("utf-8")
        assert 'fill="#181512"' in svg_text, (
            f"{svg_path.name} must use the #181512 dark-mode-safe editorial card canvas"
        )


def test_post_15_compiles_cleanly_in_site_build(tmp_path: pathlib.Path) -> None:
    site_build = _load_module("wolfepack_site_build", SITE_DIR / "build.py")
    out_dir = tmp_path / "dist"
    res = site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=SITE_DIR / "static",
        out_dir=out_dir,
    )
    post_15 = next((p for p in res.posts if p.number == "15"), None)
    assert post_15 is not None, "Post 15 not cataloged by site/build.py"
    assert post_15.route == POST_15_ROUTE
    assert post_15.hero_image == "/assets/blog-15-hero.jpg"
    assert post_15.diagram_image == "/assets/blog-15-diagram.svg"
    assert post_15.published_date == "2026-12-21"

    html_path = out_dir / "blog" / post_15.slug / "index.html"
    assert html_path.is_file()
    page_html = html_path.read_text(encoding="utf-8")
    assert "/assets/blog-15-hero.jpg" in page_html
    assert "/assets/blog-15-diagram.svg" in page_html
    assert "/assets/blog-15-harbor-diagram.svg" in page_html
    assert f'<link rel="canonical" href="https://wolfepack.dev{POST_15_ROUTE}">' in page_html
    assert "data-toc" in page_html
    assert 'class="article-nav"' in page_html
