"""Founder Mode Phase 1 (wp-643.39): site/content copy-extraction contract tests.

Hermetic coverage for extracting the editable user-facing copy of /, /founder and
/charter out of hardcoded strings in `site/build.py`:

  - `site/content/{landing,founder,charter}.json` exist as valid UTF-8 LF JSON (no
    BOM) with flat `"<dotted.key>" -> {"mode": "text"|"inline", "value": str}`
    entries, per-page coverage minimums, and the pinned live wording preserved
    verbatim ("Six Draft Articles That Cannot Be Sold Out", "Harvard CS").
  - `site/build.py` stamps every editable element with `data-copy-key` /
    `data-copy-mode` attributes and emits `dist/copy-manifest.json` (schema
    `wolfepack-copy-manifest.v1`) mapping each full key to `{file, page, key, mode}`
    for Phase 2 server-side copy validation. Phase 3 (wp-643.41) adds a sorted
    `markdown` allow-list section to the same file without touching `schema`,
    `pages` or `keys`.
  - Manifest <-> HTML <-> content-file consistency, both directions: every manifest
    key appears in the rendered page exactly once with the manifest's mode, and
    every committed content key is stamped and listed.
  - Editing a key in a temp copy of the content propagates into the rebuilt HTML:
    text-mode values HTML-escape `<`/`>` (neutralizing `<script>`) while pinned
    entities such as `&middot;` pass through, inline-mode values insert verbatim,
    and unknown `{{term:...}}` tokens fail loudly with a KeyError.
  - `site/Dockerfile` copies `site/content` into the builder image.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import shutil
import sys
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
CONTENT_DIR = SITE_DIR / "content"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"


def _load_module(name: str, file_path: pathlib.Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, file_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


site_build = _load_module("wolfepack_site_build_643_39", SITE_DIR / "build.py")

COPY_SCHEMA_ID = "wolfepack-copy-manifest.v1"
PAGES = ("landing", "founder", "charter")
PAGE_ROUTES = {
    "landing": "index.html",
    "founder": "founder/index.html",
    "charter": "charter/index.html",
}
MIN_KEY_COUNTS = {"landing": 20, "founder": 12, "charter": 14}
STAMP_RE = re.compile(r'data-copy-key="([^"]+)" data-copy-mode="([^"]+)"')


def _build_into(out_dir: pathlib.Path, content_dir: pathlib.Path | None = None) -> pathlib.Path:
    """Full hermetic `build_site(...)` run; `content_dir=None` uses the committed copy."""
    kwargs: dict[str, Any] = {
        "wiki_dir": WIKI_DIR,
        "static_dir": SITE_DIR / "static",
        "out_dir": out_dir,
    }
    if content_dir is not None:
        kwargs["content_dir"] = content_dir
    site_build.build_site(**kwargs)
    return out_dir


@pytest.fixture(scope="module")
def built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wolfepack_copy_extract_dist")
    return _build_into(out_dir)


def _load_content(page: str, content_dir: pathlib.Path = CONTENT_DIR) -> dict[str, Any]:
    return json.loads((content_dir / f"{page}.json").read_bytes().decode("utf-8"))


def test_content_files_are_valid_utf8_lf_json() -> None:
    for page in PAGES:
        path = CONTENT_DIR / f"{page}.json"
        assert path.is_file(), f"missing content file: {path}"
        raw = path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{page}.json must not carry a UTF-8 BOM"
        assert b"\r" not in raw, f"{page}.json must use LF line endings only"
        data = json.loads(raw.decode("utf-8"))  # raises on invalid UTF-8 or JSON
        assert isinstance(data, dict) and data, f"{page}.json must be a non-empty object"
        for key, entry in data.items():
            assert isinstance(key, str) and key.strip(), f"{page}.json has a blank key"
            assert isinstance(entry, dict), f"{page}.{key} must be an object"
            assert set(entry) == {"mode", "value"}, f"{page}.{key} must carry exactly mode+value"
            assert entry["mode"] in ("text", "inline"), f"{page}.{key} has unknown mode {entry['mode']!r}"
            assert isinstance(entry["value"], str), f"{page}.{key} value must be a string"


def test_coverage_minimums_and_structure() -> None:
    for page, minimum in MIN_KEY_COUNTS.items():
        data = _load_content(page)
        assert len(data) >= minimum, f"{page}.json carries {len(data)} keys, minimum is {minimum}"

    landing = _load_content("landing")
    for key in (
        "masthead.dateline",
        "hero.deck",
        "s1.heading",
        "s2.heading",
        "s3.heading",
        "s4.heading",
        "s5.heading",
        "federation.heading",
        "stories.heading",
        "early.heading",
        "benchmarks.heading",
    ):
        assert key in landing, f"landing.json is missing required key {key}"

    founder = _load_content("founder")
    for key in (
        "hero.eyebrow",
        "hero.title",
        "hero.lead",
        "inflection.heading",
        "comparison.heading",
        "creed.heading",
        "reading.heading",
    ):
        assert key in founder, f"founder.json is missing required key {key}"

    charter = _load_content("charter")
    for key in (
        "wip.tag",
        "hero.eyebrow",
        "hero.title",
        "hero.lead",
        "preamble.heading",
        "membership.heading",
        "articles.heading",
        "surplus.heading",
        "wip_status.heading",
        "explore.heading",
    ):
        assert key in charter, f"charter.json is missing required key {key}"
    # All six charter articles must be editable, piece by piece.
    for i in range(1, 7):
        for part in ("num", "title", "body"):
            assert f"articles.article{i}.{part}" in charter, f"charter.json missing article{i}.{part}"


def test_pinned_wording_preserved_verbatim() -> None:
    charter = _load_content("charter")
    assert charter["articles.heading"]["value"] == "Six Draft Articles That Cannot Be Sold Out"
    founder = _load_content("founder")
    assert founder["stat1.value"]["value"] == "Harvard CS"
    assert "Harvard CS" in founder["portrait.meta"]["value"]


def test_copy_manifest_schema_and_content_consistency(built_dist: pathlib.Path) -> None:
    path = built_dist / "copy-manifest.json"
    assert path.is_file(), "build must emit copy-manifest.json"
    raw = path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "copy-manifest.json must not carry a BOM"
    assert b"\r" not in raw, "copy-manifest.json must use LF line endings"

    def _reject_unsorted(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        flat = [k for k, _ in pairs]
        assert flat == sorted(flat), f"copy-manifest.json keys must be sorted, got {flat[:5]}"
        return dict(pairs)

    manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=_reject_unsorted)
    # Phase 3 (wp-643.41) adds the sorted "markdown" allow-list beside the
    # Phase 1/2 keys; the original three-section contract is unchanged.
    assert set(manifest) == {"schema", "pages", "keys", "markdown"}
    assert manifest["schema"] == COPY_SCHEMA_ID
    assert manifest["pages"] == list(PAGES)
    keys = manifest["keys"]
    assert isinstance(keys, dict) and keys

    for page in PAGES:
        content = _load_content(page)
        expected_full = {f"{page}.{key}" for key in content}
        page_keys = {full for full, entry in keys.items() if entry["page"] == page}
        assert page_keys == expected_full, (
            f"{page}: manifest keys must match committed content keys exactly "
            f"(missing {sorted(expected_full - page_keys)[:5]}, "
            f"extra {sorted(page_keys - expected_full)[:5]})"
        )
        for full, entry in keys.items():
            if entry["page"] != page:
                continue
            assert set(entry) == {"file", "page", "key", "mode"}, f"{full} entry shape"
            assert full == f"{page}.{entry['key']}", f"{full}: full key must be page-prefixed"
            assert entry["file"] == f"site/content/{page}.json", f"{full}: wrong content file"
            assert entry["mode"] == content[entry["key"]]["mode"], f"{full}: mode disagrees with content file"


def test_every_manifest_key_is_stamped_in_rendered_html(built_dist: pathlib.Path) -> None:
    manifest_keys = json.loads(
        (built_dist / "copy-manifest.json").read_text(encoding="utf-8")
    )["keys"]
    for page in PAGES:
        html = (built_dist / PAGE_ROUTES[page]).read_text(encoding="utf-8")
        stamps = STAMP_RE.findall(html)
        page_keys = {
            full: entry["mode"] for full, entry in manifest_keys.items() if entry["page"] == page
        }
        stamp_keys = {key for key, _mode in stamps}
        assert stamp_keys == set(page_keys), (
            f"{page}: stamped keys must equal manifest keys "
            f"(missing {sorted(set(page_keys) - stamp_keys)[:5]}, "
            f"extra {sorted(stamp_keys - set(page_keys))[:5]})"
        )
        assert len(stamps) == len(page_keys), (
            f"{page}: every key must be stamped exactly once "
            f"({len(stamps)} stamps for {len(page_keys)} keys)"
        )
        modes_by_key = dict(stamps)
        for full, mode in page_keys.items():
            assert modes_by_key[full] == mode, f"{full}: stamped mode disagrees with manifest"


def _tmp_content_with_edit(tmp_path: pathlib.Path, page: str, key: str, new_value: str) -> pathlib.Path:
    """Copy the committed content dir to tmp and override one key's value."""
    content_dir = tmp_path / "content"
    shutil.copytree(CONTENT_DIR, content_dir)
    path = content_dir / f"{page}.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data[key]["value"] = new_value
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return content_dir


def test_text_mode_edit_propagates_and_escapes_markup(tmp_path: pathlib.Path) -> None:
    content_dir = _tmp_content_with_edit(
        tmp_path,
        "landing",
        "s1.heading",
        "Edited heading <script>alert(1)</script> & still text",
    )
    out_dir = tmp_path / "dist"
    _build_into(out_dir, content_dir)
    html = (out_dir / PAGE_ROUTES["landing"]).read_text(encoding="utf-8")
    assert 'data-copy-key="landing.s1.heading" data-copy-mode="text"' in html
    # `<`/`>` are escaped (script neutralized); `&` and pinned entities pass through.
    assert "Edited heading &lt;script&gt;alert(1)&lt;/script&gt; & still text" in html
    assert "<script>alert(1)</script>" not in html


def test_inline_mode_edit_propagates_verbatim(tmp_path: pathlib.Path) -> None:
    content_dir = _tmp_content_with_edit(
        tmp_path,
        "landing",
        "s4.heading",
        "Edited <em>inline</em> heading",
    )
    out_dir = tmp_path / "dist"
    _build_into(out_dir, content_dir)
    html = (out_dir / PAGE_ROUTES["landing"]).read_text(encoding="utf-8")
    assert (
        'data-copy-key="landing.s4.heading" data-copy-mode="inline">'
        "Edited <em>inline</em> heading</h2>" in html
    )


def test_unknown_term_token_fails_loudly(tmp_path: pathlib.Path) -> None:
    content_dir = _tmp_content_with_edit(
        tmp_path,
        "landing",
        "s4.heading",
        "Bad <strong>{{term:Nonexistent Term}}</strong>",
    )
    out_dir = tmp_path / "dist"
    with pytest.raises(KeyError):
        _build_into(out_dir, content_dir)


def test_dockerfile_copies_site_content() -> None:
    dockerfile = (SITE_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY site/content /src/site/content" in dockerfile
    assert "--content-dir /src/site/content" in dockerfile


def test_module_constants() -> None:
    assert site_build.DEFAULT_CONTENT_DIR == CONTENT_DIR
    assert site_build.COPY_SCHEMA_ID == COPY_SCHEMA_ID
    assert tuple(site_build.COPY_PAGES) == PAGES


def test_renderers_stamp_committed_copy_by_default() -> None:
    landing_html = site_build._render_landing_page([], [])
    assert 'data-copy-key="landing.masthead.dateline" data-copy-mode="text"' in landing_html
    assert 'data-copy-key="landing.hero.deck" data-copy-mode="inline"' in landing_html

    founder_html = site_build._render_founder_page([])
    assert 'data-copy-key="founder.hero.title" data-copy-mode="inline"' in founder_html

    charter_html = site_build._render_charter_page()
    assert 'data-copy-key="charter.articles.heading" data-copy-mode="text"' in charter_html