"""Comprehensive unit, contract, and Playwright Chromium E2E tests for `/docs/concepts` (`wp-643.13`).

Verifies:
  1. `/docs/concepts` hub + ALL 16 mandatory concept pages with EXACT concept-name titles
     across 4 groups (Pack Hierarchy, Workspaces, Observability & Cadence, Companion Core Concepts).
  2. Strict hygiene: 0 broken internal links, 0 missing assets, 0 external CDNs, 0 GitHub leaks,
     0 private app identifiers, 0 inline `style=` attributes, and strict CSP compliance.
  3. Intra-page navigation contract on EVERY concept page:
       - Sticky On-This-Page TOC (`details[data-toc]`)
       - 4-group Concept Sidebar with all 16 links and active `aria-current="page"`
       - Quick-Jump Section Pills (`nav.concept-quickjump`)
       - At-a-Glance strip, Related Concepts cards, and Prev / Next Concept links
  4. All 6 interactive zero-CDN simulators (`kv-thrash`, `pulse-window`, `pack-hierarchy`,
     `fleet-runway`, `bead-dag`, `permission-router`) mount and react live to sliders, toggles,
     and clicks in Playwright Chromium across Dark + Light themes and Desktop (1440x900) +
     Mobile (390x844) viewports with 0 console errors, 0 pageerrors, 0 failed requests, and
     0 horizontal overflow, plus all 7 companion editorial SVGs rendering crisply.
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
import urllib.error
import urllib.request
from html.parser import HTMLParser
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"
WIKI_DIR = REPO_ROOT / "docs" / "wiki"
CONCEPTS_DIR = SITE_DIR / "concepts"

EXPECTED_GROUPS: tuple[str, ...] = (
    "Pack Hierarchy",
    "Workspaces",
    "Observability & Cadence",
    "Companion Core Concepts",
    "Foundations & Sovereignty",
)

EXPECTED_CONCEPTS: tuple[tuple[str, str, str], ...] = (
    ("den-lead", "Den Lead", "Pack Hierarchy"),
    ("alpha", "Alpha", "Pack Hierarchy"),
    ("beta", "Beta", "Pack Hierarchy"),
    ("pup", "Pup", "Pack Hierarchy"),
    ("command", "Command", "Workspaces"),
    ("threads", "Threads", "Workspaces"),
    ("inbox", "Inbox", "Workspaces"),
    ("tasks-beads", "Tasks / Beads", "Workspaces"),
    ("performance", "Performance", "Observability & Cadence"),
    ("simulations", "Simulations", "Observability & Cadence"),
    ("pulse", "Pulse", "Observability & Cadence"),
    ("pack-sprint", "Pack Sprint", "Observability & Cadence"),
    ("project-packs-bridge", "Project Packs & Bridge", "Companion Core Concepts"),
    ("permissions-guardrails", "Permissions & Guardrails", "Companion Core Concepts"),
    ("skills-standing-rules", "Skills & Standing Rules", "Companion Core Concepts"),
    ("council", "Council", "Companion Core Concepts"),
    ("decentralized-federation", "Decentralized Federation & Idle Compute", "Foundations & Sovereignty"),
    ("local-silicon-open-weight", "Local Silicon & Open-Weight Models", "Foundations & Sovereignty"),
    ("frontier-cloud-tokens", "Frontier Cloud & Token Economics", "Foundations & Sovereignty"),
    ("agent-os-runtime", "Agent OS, Runtime & Harness Sovereignty", "Foundations & Sovereignty"),
)

COMPANION_DIAGRAM_SLUGS: tuple[str, ...] = (
    "command",
    "threads",
    "inbox",
    "pack-sprint",
    "project-packs-bridge",
    "skills-standing-rules",
    "council",
    "agent-os-runtime",
    "frontier-cloud-tokens",
    "local-silicon-open-weight",
    "decentralized-federation",
)

# Per-page storytelling arcs. Most concept pages share the classic arc; permissions-
# guardrails carries the approved wp-643.20 v2 Gate 0 refresh, whose narrative
# sections replace the old "Mental Model & Story" heading.
CONCEPT_STORY_ARC: dict[str, tuple[str, ...]] = {
    "permissions-guardrails": (
        "at-a-glance",
        "why-the-permission-system-is-built-this-way",
        "interactive-visual",
        "the-three-step-gate-0-pipeline-autonomous-in-fence",
        "what-happens-when-a-request-gets-approved-the-direct-4100-return-chain",
        "how-a-brand-new-alpha-runs-init-safely-before-it-has-a-project-fence",
        "what-happens-when-you-change-the-paradigm",
        "radical-honesty-what-gets-better-what-could-still-slip",
        "how-to-use-it",
        "rules-of-thumb",
        "related-concepts",
    ),
}
_DEFAULT_STORY_ARC: tuple[str, ...] = (
    "at-a-glance",
    "mental-model-story",
    "how-to-use-it",
    "rules-of-thumb",
    "related-concepts",
)

EXTERNAL_CDN_RE = re.compile(
    r"https?://(?:fonts\.googleapis\.com|fonts\.gstatic\.com|cdn\.jsdelivr\.net|unpkg\.com|cdnjs\.cloudflare\.com)",
    re.IGNORECASE,
)
FORBIDDEN_GITHUB_RE = re.compile(
    r"raw\.githubusercontent\.com|github\.com/dion-hagan/(?!wolfepack(?:/|$|[?#\"'\s<>\)\]]))",
    re.IGNORECASE,
)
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


class _ConceptPageParser(HTMLParser):
    """Inspect headings, inline styles, inline scripts, and key nav structures."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.h1_text = ""
        self._in_h1 = False
        self.h2_ids: list[str] = []
        self.quickjump_hrefs: list[str] = []
        self.inline_style_tags: list[str] = []
        self.inline_script_count = 0
        self._in_script = False
        self._script_has_src = False
        self._script_buf = ""
        self.has_toc = False
        self.has_article_nav = False
        self.has_glance = False
        self.has_related_grid = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        amap = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if "style" in amap:
            self.inline_style_tags.append(t)
        if t == "script":
            self._in_script = True
            self._script_has_src = bool(amap.get("src"))
            self._script_buf = ""
        elif t == "h1":
            self._in_h1 = True
        elif t == "h2" and amap.get("id"):
            self.h2_ids.append(amap["id"])
        elif t == "a" and "quickjump-pill" in amap.get("class", "").split():
            self.quickjump_hrefs.append(amap.get("href", ""))
        elif t == "details" and "data-toc" in amap:
            self.has_toc = True
        elif t == "nav" and "article-nav" in amap.get("class", "").split():
            self.has_article_nav = True
        elif t == "dl" and "concept-glance-grid" in amap.get("class", "").split():
            self.has_glance = True
        elif t == "div" and "related-concepts-grid" in amap.get("class", "").split():
            self.has_related_grid = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "h1":
            self._in_h1 = False
        elif t == "script":
            if not self._script_has_src and self._script_buf.strip():
                self.inline_script_count += 1
            self._in_script = False
            self._script_buf = ""

    def handle_data(self, data: str) -> None:
        if self._in_h1:
            self.h1_text += data
        if self._in_script:
            self._script_buf += data


def _start_server(dist_dir: pathlib.Path, db_path: pathlib.Path) -> tuple[Any, str]:
    srv = site_server.create_server(
        dist_dir=dist_dir,
        db_path=db_path,
        host="127.0.0.1",
        port=0,
        rate_limit_max=60,
        log_stream=io.StringIO(),
    )
    thread = threading.Thread(
        target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _http_get(url: str) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            hdrs = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, hdrs, resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        hdrs = {k.lower(): v for k, v in err.headers.items()}
        return err.code, hdrs, err.read().decode("utf-8", errors="replace")


@pytest.fixture(scope="module")
def concepts_built_dist(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    out_dir = tmp_path_factory.mktemp("wolfepack_site_concepts")
    result = site_build.build_site(
        wiki_dir=WIKI_DIR,
        static_dir=SITE_DIR / "static",
        concepts_dir=CONCEPTS_DIR,
        out_dir=out_dir,
    )
    assert len(result.concepts) == 20
    return out_dir


# ---------------------------------------------------------------------------
# 1. Spec, Catalog, Exact Titles, Zero Leaks & Strict CSP Structure
# ---------------------------------------------------------------------------


def test_ia_spec_and_all_16_concepts_exact_titles_and_structure(
    concepts_built_dist: pathlib.Path,
) -> None:
    spec_path = REPO_ROOT / "docs" / "specs" / "concepts-docs-ia.md"
    assert spec_path.is_file(), "Phase 1 IA spec docs/specs/concepts-docs-ia.md must exist"
    spec_text = spec_path.read_text(encoding="utf-8")
    for ref in ("Temporal", "Diátaxis", "Grafana", "Linear", "Dagster", "Starlight"):
        assert ref in spec_text, f"IA spec missing OSS research reference: {ref}"

    manifest = json.loads((concepts_built_dist / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["routes"]["concepts"] == "/docs/concepts"
    assert manifest["counts"]["concepts"] == 20
    assert len(manifest["concepts"]) == 20

    actual = [(c["slug"], c["title"], c["group"]) for c in manifest["concepts"]]
    assert actual == list(EXPECTED_CONCEPTS), (
        f"Concept catalog mismatch.\nExpected: {list(EXPECTED_CONCEPTS)}\nActual: {actual}"
    )

    # /docs/concepts hub checks
    hub_html = (concepts_built_dist / "docs" / "concepts" / "index.html").read_text(
        encoding="utf-8"
    )
    assert not EXTERNAL_CDN_RE.search(hub_html)
    assert not FORBIDDEN_GITHUB_RE.search(hub_html)
    assert not _FORBIDDEN_PRIVATE_RE.search(hub_html)
    for grp in EXPECTED_GROUPS:
        assert html.escape(grp) in hub_html
    for slug, title, _grp in EXPECTED_CONCEPTS:
        assert f'href="/docs/concepts/{slug}"' in hub_html
        assert html.escape(title) in hub_html

    # Every single one of the 16 concept pages
    for slug, exact_title, exact_group in EXPECTED_CONCEPTS:
        page_path = concepts_built_dist / "docs" / "concepts" / slug / "index.html"
        assert page_path.is_file(), f"Missing built concept page: {page_path}"
        html_text = page_path.read_text(encoding="utf-8")

        assert not EXTERNAL_CDN_RE.search(html_text), f"External CDN URL in {slug}"
        assert not FORBIDDEN_GITHUB_RE.search(html_text), f"GitHub leak in {slug}"
        assert not _FORBIDDEN_PRIVATE_RE.search(html_text), f"Private app leak in {slug}"
        assert "[[CONCEPT_VISUAL]]" not in html_text, f"Unreplaced visual slot in {slug}"
        assert f"<title>{html.escape(exact_title)} — WolfePack Concepts</title>" in html_text

        parser = _ConceptPageParser()
        parser.feed(html_text)
        assert parser.h1_text.strip() == exact_title, (
            f"Expected exact concept H1 {exact_title!r}, got {parser.h1_text!r}"
        )
        assert parser.inline_style_tags == [], (
            f"Inline style attributes violate strict CSP on {slug}: {parser.inline_style_tags}"
        )
        assert parser.inline_script_count == 0, f"Inline script found on {slug}"
        assert parser.has_toc, f"Missing sticky TOC on {slug}"
        assert parser.has_article_nav, f"Missing Prev/Next nav on {slug}"
        assert parser.has_glance, f"Missing At-a-Glance strip on {slug}"
        assert parser.has_related_grid, f"Missing Related Concepts cards on {slug}"

        # Exact storytelling arc headings & Quick-Jump pills
        assert len(parser.quickjump_hrefs) >= 6, (
            f"Expected >= 6 Quick-Jump pills on {slug}, got {parser.quickjump_hrefs}"
        )
        for qhref in parser.quickjump_hrefs:
            assert qhref.startswith("#")
            assert qhref[1:] in parser.h2_ids, f"Quick-Jump {qhref} target missing on {slug}"
        for expected_sec in CONCEPT_STORY_ARC.get(slug, _DEFAULT_STORY_ARC):
            assert expected_sec in parser.h2_ids, (
                f"Missing storytelling arc heading #{expected_sec} on {slug}"
            )

        if slug == "beta":
            # wp-643.30 Hybrid Delegation refresh: Betas are scoped multi-PR epic
            # coordinators (<=2/pack) that archive on merge and park in Low-Spend Mode.
            for phrase in (
                "Hybrid Delegation",
                "1–3 file Beads",
                "Fast Path (1–3 files)",
                "Epic Path (multi-PR / parallel worktrees)",
                "≤ 2",
                "≤2/pack",
                "multi-PR",
                "archive automatically on merge",
                "Archive automatically on merge",
                "Low-Spend Mode",
                "free local",
            ):
                assert phrase in html_text, (
                    f"Hybrid Delegation copy phrase missing on /docs/concepts/beta: {phrase!r}"
                )
            assert "2–3 concurrent Betas is the sweet spot" not in html_text, (
                "Stale Beta cap guidance leaked into the built /docs/concepts/beta page"
            )

        if slug == "permissions-guardrails":
            # wp-643.20 v2 refresh: the approved Gate 0 hierarchy copy replaced the
            # old 3-tier router narrative; key phrases must survive the build.
            for phrase in (
                "Gate 0 Trust Fence",
                "fail-closed, three-step checkpoint",
                "Why the Permission System Is Built This Way",
                "Autonomous In-Fence",
                "Strict Allow-List",
                "Human-Only",
                "--dangerously-skip-permissions",
                "gate0-tool-audit.jsonl",
                "fail_closed:fence_violation",
                "WOLFEDEN_SELF_INIT=1",
                "fail_closed:missing_policy",
                "permissions.json",
                "human_approval_required",
            ):
                assert phrase in html_text, (
                    f"v2 copy phrase missing on permissions-guardrails: {phrase!r}"
                )
            assert "3-Tier Delegated Trust Fence" not in html_text, (
                "Stale v1 title phrase leaked into the built permissions-guardrails page"
            )
            assert "Mental Model &amp; Story" not in html_text, (
                "Stale v1 'Mental Model & Story' heading leaked into the built page"
            )
            for heading_id in (
                "the-three-step-gate-0-pipeline-autonomous-in-fence",
                "what-happens-when-a-request-gets-approved-the-direct-4100-return-chain",
                "how-a-brand-new-alpha-runs-init-safely-before-it-has-a-project-fence",
                "radical-honesty-what-gets-better-what-could-still-slip",
            ):
                assert f'id="{heading_id}"' in html_text, (
                    f"Missing v2 section id #{heading_id} on permissions-guardrails"
                )

        # Grouped 4-section Concept Sidebar contains all 4 groups & active aria-current
        for grp in EXPECTED_GROUPS:
            assert f'<div class="concept-sidebar-group-title">{html.escape(grp)}</div>' in html_text
        assert f'href="/docs/concepts/{slug}" aria-current="page"' in html_text
        assert html.escape(exact_group) in html_text


# ---------------------------------------------------------------------------
# 1b. wp-643.20 v2 Simulator Port Contract (mount metadata + zero-inline CSP)
# ---------------------------------------------------------------------------


def test_permission_router_v2_mount_metadata_and_zero_inline_markup() -> None:
    """The permission-router simulator mount carries v2 metadata and strict-CSP markup."""
    diagrams_mod = _load_module("wolfepack_concepts_diagrams", CONCEPTS_DIR / "diagrams.py")
    markup = diagrams_mod.render_concept_visual(
        visual_kind="interactive",
        visual_id="permission-router",
        visual_focus="",
        concept_title="Permissions & Guardrails",
    )
    assert 'data-concept-sim="permission-router"' in markup
    assert 'class="concept-sim-stage" data-sim-stage' in markup
    assert 'aria-label="Permissions &amp; Guardrails Simulator"' in markup
    assert "Interactive Hierarchy &amp; Gate 0 Flow" in markup
    assert "Permissions &amp; Guardrails Simulator" in markup
    for phrase in (
        "Autonomous In-Fence",
        "Strict Allow-List",
        "Human-Only",
        "New Alpha /init",
        "YOLO Mode",
        ":4100",
        "speed slider",
    ):
        assert phrase in markup, f"v2 simulator subtitle missing phrase: {phrase!r}"
    # Strict CSP: the server-rendered mount carries no inline styles or scripts
    assert 'style="' not in markup
    assert "<script" not in markup


def test_concepts_js_source_emits_zero_inline_styles() -> None:
    """concepts.js must never write inline style attributes or CSSOM style (strict CSP)."""
    js = (SITE_DIR / "static" / "concepts.js").read_text(encoding="utf-8")
    assert ".style." not in js
    assert 'setAttribute("style"' not in js
    assert 'style="' not in js
    # The v2 Gate 0 simulator port must be present with its tone-class hooks
    for hook in (
        "mountPermissionRouter",
        "data-pg-mode",
        "data-pg-speed-slider",
        "data-pg-toggle-play",
        "data-pg-reset",
        "pg-pt-",
        "WOLFEDEN_SELF_INIT=1",
    ):
        assert hook in js, f"concepts.js missing v2 simulator hook: {hook!r}"


# ---------------------------------------------------------------------------
# 1c. wp-643.14 All-16 Regression Checks (Diagrams, Simulators, CSP, Links)
# ---------------------------------------------------------------------------


def test_all_16_concepts_diagrams_simulators_csp_and_link_formatting(
    concepts_built_dist: pathlib.Path,
) -> None:
    """Verify visuals, SVG XML/bounds, simulator bindings, CSP, links, and CSS."""
    import xml.etree.ElementTree as ET

    js = (SITE_DIR / "static" / "concepts.js").read_text(encoding="utf-8")
    css = (SITE_DIR / "static" / "styles.css").read_text(encoding="utf-8")

    # 1. Strict CSP static checks on concepts.js
    for forbidden_pat in (
        r"\.innerHTML\b",
        r"\.outerHTML\b",
        r"\.insertAdjacentHTML\b",
        r"document\.write\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
        r"\.style\.[a-zA-Z]+\s*=",
        r"""setAttribute\s*\(\s*["']style["']""",
    ):
        assert not re.search(forbidden_pat, js), (
            f"concepts.js violates strict CSP (matched {forbidden_pat!r})"
        )

    # Extract registered simulator kinds from initConceptSimulators()
    init_m = re.search(r"function initConceptSimulators\(\)\s*\{.*?\n  \}", js, re.S)
    assert init_m, "concepts.js missing initConceptSimulators()"
    registered_sims = set(re.findall(r'\bkind\s*===\s*"([a-z0-9-]+)"', init_m.group(0)))
    assert registered_sims == {
        "kv-thrash",
        "pulse-window",
        "pack-hierarchy",
        "fleet-runway",
        "bead-dag",
        "permission-router",
    }

    # Build known built routes set for internal link validation
    known_routes = {"/"}
    for p in concepts_built_dist.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(concepts_built_dist).as_posix()
        if rel.endswith("/index.html"):
            known_routes.add("/" + rel[: -len("/index.html")])
        elif rel == "index.html":
            known_routes.add("/")
        elif rel.endswith(".html"):
            known_routes.add("/" + rel[: -len(".html")])
        else:
            known_routes.add("/" + rel)

    # 2. Check hub + all 16 concept pages
    all_concept_files = [concepts_built_dist / "docs" / "concepts" / "index.html"] + [
        concepts_built_dist / "docs" / "concepts" / slug / "index.html"
        for slug, _title, _grp in EXPECTED_CONCEPTS
    ]
    total_svgs = 0
    total_sims = 0
    for html_path in all_concept_files:
        text = html_path.read_text(encoding="utf-8")
        is_hub = html_path.parent == concepts_built_dist / "docs" / "concepts"
        label = "index" if is_hub else html_path.parent.name

        assert "CONCEPT_VISUAL" not in text, f"Unresolved CONCEPT_VISUAL on {label}"
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", text, re.I), (
            f"Inline <script> on {label}"
        )
        assert not re.search(r"""\sstyle\s*=\s*["']""", text, re.I), (
            f"Inline style= attribute on {label}"
        )
        assert not re.search(r"""\son[a-z]+\s*=\s*["']""", text, re.I), (
            f"Inline event handler attribute on {label}"
        )

        # SVG XML well-formedness, valid viewBox, valid path d, and text bounds
        svgs = re.findall(r"<svg\b[^>]*>.*?</svg>", text, re.S | re.I)
        diagram_svgs = [s for s in svgs if 'class="github-icon"' not in s]
        total_svgs += len(diagram_svgs)
        for idx, svg in enumerate(svgs):
            root = ET.fromstring(svg)
            vb = root.attrib.get("viewBox", "")
            vb_m = re.match(
                r"^\s*-?\d+(?:\.\d+)?\s+-?\d+(?:\.\d+)?\s+(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)\s*$",
                vb,
            )
            assert vb_m, f"{label} SVG#{idx} invalid viewBox={vb!r}"
            rects = []
            for elem in root.iter():
                tag = elem.tag.split("}")[-1]
                if tag == "path":
                    d = elem.attrib.get("d", "")
                    assert d and not re.search(
                        r"[^MmLlHhVvCcSsQqTtAaZz0-9\s.,+\-eE]", d
                    ), f"{label} SVG#{idx} invalid path d={d!r}"
                elif tag == "rect" and elem.attrib.get("class") != "csvg-bg":
                    rects.append(
                        (
                            int(float(elem.attrib.get("x", "0"))),
                            int(float(elem.attrib.get("y", "0"))),
                            int(float(elem.attrib.get("width", "0"))),
                            int(float(elem.attrib.get("height", "0"))),
                        )
                    )
            for elem in root.iter():
                tag = elem.tag.split("}")[-1]
                if tag != "text":
                    continue
                cls = elem.attrib.get("class", "")
                tx = int(float(elem.attrib.get("x", "0")))
                ty = int(float(elem.attrib.get("y", "0")))
                anchor = elem.attrib.get("text-anchor", "start")
                txt = (elem.text or "").strip()
                cw = (
                    7.0
                    if "mono" in cls
                    else 7.3
                    if ("kicker" in cls or "tag" in cls)
                    else 7.8
                    if "label" in cls
                    else 7.2
                    if "bar-ink" in cls
                    else 6.1
                )
                tw = len(txt) * cw
                if anchor == "middle":
                    left, right = tx - tw / 2, tx + tw / 2
                elif anchor == "end":
                    left, right = tx - tw, tx
                else:
                    left, right = tx, tx + tw
                enc = None
                for rx, ry, rw, rh in rects:
                    if rx <= tx <= rx + rw and ry <= ty <= ry + rh:
                        if enc is None or rw * rh < enc[2] * enc[3]:
                            enc = (rx, ry, rw, rh)
                if enc is not None:
                    rx, ry, rw, rh = enc
                    assert left >= rx + 4 and right <= rx + rw - 4, (
                        f"{label} SVG#{idx} text overflow: {txt!r} "
                        f"[{left:.0f}..{right:.0f}] outside rect [{rx}..{rx+rw}]"
                    )

        # Simulator mount binding check
        sims = re.findall(r"""data-concept-sim=["']([^"']+)["']""", text)
        total_sims += len(sims)
        if sims:
            assert "/static/concepts.js" in text, f"{label} missing /static/concepts.js"
            for sim_id in sims:
                assert sim_id in registered_sims, (
                    f"{label} mounts unknown simulator {sim_id!r}"
                )

        # Link-group structure & zero broken internal links
        if not is_hub:
            assert 'class="concept-quickjump"' in text, f"{label} missing .concept-quickjump"
            assert 'class="related-concepts-grid"' in text, f"{label} missing .related-concepts-grid"
            assert 'class="related-reading-row"' in text, f"{label} missing .related-reading-row"
            prose_m = re.search(
                r'<div class="prose">(.*?)</div>\s*(?:<div class="related-concepts-block"|<nav class="article-nav")',
                text,
                re.S,
            )
            assert prose_m, f"{label} missing .prose container"
            prose = prose_m.group(1)
            assert not re.search(r"</a><a\b", prose), (
                f"{label} has cramped unspaced adjacent links inside .prose"
            )

        for href in sorted(set(re.findall(r"""href=["'](/[^"'#?]*)["'#?]""", text))):
            if href.startswith("/static/") or href.startswith("/assets/"):
                continue
            assert href in known_routes, f"{label} has broken internal link {href!r}"

    assert total_svgs == len(COMPANION_DIAGRAM_SLUGS)
    assert total_sims == 20 - len(COMPANION_DIAGRAM_SLUGS)

    # 3. CSS checks for link-group spacing, simulator fallback, dark/light & mobile
    for selector in (
        ".prose a",
        '[data-theme="light"] .prose a',
        ".concepts-orientation-strip",
        ".concept-quickjump",
        ".related-concepts-grid",
        ".related-reading-row",
        ".concept-sim-stage",
        ".concept-sim-noscript",
        ".sim-svg",
        "@media (max-width: 720px)",
    ):
        assert selector in css, f"styles.css missing required selector/rule: {selector}"


# ---------------------------------------------------------------------------
# 2. Playwright Chromium E2E: Hub, All 6 Interactive Simulators, 7 Editorial SVGs
#    Dark + Light themes × Desktop (1440x900) + Mobile (390x844)
# ---------------------------------------------------------------------------


def _assert_no_overflow(page: Any, label: str) -> None:
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1, f"{label}: horizontal overflow {overflow}px"


def _set_range_value(page: Any, selector: str, value: int) -> None:
    page.locator(selector).evaluate(
        """(el, val) => {
            el.value = String(val);
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }""",
        value,
    )


def test_playwright_concepts_hub_simulators_and_diagrams_dark_light_desktop_mobile(
    concepts_built_dist: pathlib.Path, tmp_path: pathlib.Path
) -> None:
    from playwright.sync_api import sync_playwright

    srv, base = _start_server(concepts_built_dist, tmp_path / "concepts_e2e.db")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                viewports = [
                    ("desktop", {"width": 1440, "height": 900}),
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
                        lambda req: bad_responses.append(f"FAILED {req.url}"),
                    )

                    # A. /docs/concepts hub in Dark & Light
                    page.goto(f"{base}/docs/concepts", wait_until="networkidle")
                    assert page.locator("html").get_attribute("data-theme") == "dark"
                    assert page.locator(".concept-card").count() == 20
                    _assert_no_overflow(page, f"{vp_name}-concepts-hub-dark")

                    # Filter pill isolates 4 cards cleanly, then resets to 20
                    page.locator('[data-filter-pill="pack-hierarchy"]').click()
                    assert page.locator(".concept-card:visible").count() == 4
                    page.locator('[data-filter-pill="all"]').click()
                    assert page.locator(".concept-card:visible").count() == 20

                    # Instant search finds KV Thrash concept with Concept badge
                    page.locator("[data-site-search]").fill("KV Thrash")
                    page.wait_for_function(
                        "() => Array.from(document.querySelectorAll('[data-search-results] .search-result-item'))"
                        ".some(e => e.getAttribute('href') === '/docs/concepts/performance')",
                        timeout=5000,
                    )
                    perf_hit = page.locator(
                        "[data-search-results] .search-result-item[href='/docs/concepts/performance']"
                    )
                    assert "concept" in perf_hit.locator(".search-result-badge").inner_text().lower()
                    page.click("[data-search-clear]")

                    # Test BOTH Dark and Light themes across all 6 interactive simulators
                    for theme in ("dark", "light"):
                        cur_theme = page.locator("html").get_attribute("data-theme")
                        if cur_theme != theme:
                            page.click("[data-theme-toggle]")
                            assert page.locator("html").get_attribute("data-theme") == theme

                        tag = f"{vp_name}-{theme}"

                        # 1. KV Thrash Simulator (/docs/concepts/performance)
                        page.goto(f"{base}/docs/concepts/performance", wait_until="networkidle")
                        assert page.locator("html").get_attribute("data-theme") == theme
                        page.wait_for_selector('[data-concept-sim="kv-thrash"][data-sim-ready="true"]')
                        _assert_no_overflow(page, f"{tag}-kv-thrash")
                        if vp_name == "desktop":
                            assert page.locator(".toc-aside").evaluate(
                                "el => window.getComputedStyle(el).position"
                            ) == "sticky"
                        else:
                            # Mobile SVG maintains readable width inside scroll container without page overflow
                            mob_svg_w = page.locator(".concept-sim svg.concept-svg").bounding_box()["width"]
                            assert mob_svg_w >= 640, f"{tag}: mobile SVG too narrow to read: {mob_svg_w}px"
                        if theme == "light":
                            kicker_color = page.locator(".concept-sim-kicker").evaluate(
                                "el => window.getComputedStyle(el).color"
                            )
                            assert kicker_color == "rgb(153, 60, 9)", (
                                f"{tag}: light-theme .concept-sim-kicker must use v2 --accent-strong (#993c09, AA), got {kicker_color!r}"
                            )
                        assert "192 tok/s" in page.locator(".concept-sim").inner_text()
                        _set_range_value(page, '[data-sim-slider="kv-slots"]', 7)
                        assert page.locator(".sim-callout.is-danger").count() == 1
                        assert "8 tok/s" in page.locator(".concept-sim").inner_text()
                        assert "56 tok/s" in page.locator(".concept-sim").inner_text()
                        assert "Eviction Loop" in page.locator(".sim-callout").inner_text()
                        page.locator('[data-kv-preset="3"]').click()
                        assert "2B / 1R" in page.locator(".concept-sim").inner_text()
                        assert "60 tok/s" in page.locator(".concept-sim").inner_text()

                        # 2. Pulse Window Scrubber (/docs/concepts/pulse)
                        page.goto(f"{base}/docs/concepts/pulse", wait_until="networkidle")
                        page.wait_for_selector('[data-concept-sim="pulse-window"][data-sim-ready="true"]')
                        _assert_no_overflow(page, f"{tag}-pulse-window")
                        _set_range_value(page, '[data-sim-slider="pulse-minute"]', 61)
                        assert "Lock Drain" in page.locator(".concept-sim").inner_text()
                        page.locator('[data-pulse-preset="64"]').click()
                        assert "Auto-Resume" in page.locator(".concept-sim").inner_text()
                        page.locator("[data-pulse-drift-toggle]").click()
                        assert "Skip-If-Clean" in page.locator(".concept-sim").inner_text()

                        # 3. Pack Hierarchy Explorer (/docs/concepts/den-lead & /docs/concepts/pup)
                        page.goto(f"{base}/docs/concepts/den-lead", wait_until="networkidle")
                        page.wait_for_selector('[data-concept-sim="pack-hierarchy"][data-sim-ready="true"]')
                        _assert_no_overflow(page, f"{tag}-pack-hierarchy")
                        assert page.locator('[data-tier-btn="den-lead"]').get_attribute("aria-pressed") == "true"
                        page.locator('[data-tier-btn="pup"]').click()
                        assert page.locator('[data-tier-btn="pup"]').get_attribute("aria-pressed") == "true"
                        assert "STATUS: BLOCKED" in page.locator(".sim-inspector").inner_text()
                        # Keyboard Enter on SVG node activates tier and preserves keyboard focus
                        page.locator('[data-svg-tier="beta"]').focus()
                        page.keyboard.press("Enter")
                        assert page.locator('[data-tier-btn="beta"]').get_attribute("aria-pressed") == "true"
                        focused_tier = page.evaluate(
                            "() => document.activeElement && document.activeElement.getAttribute('data-svg-tier')"
                        )
                        assert focused_tier == "beta", f"{tag}: focus lost after SVG tier activation: {focused_tier!r}"

                        # 4. What-If Fleet Runway Slider (/docs/concepts/simulations)
                        page.goto(f"{base}/docs/concepts/simulations", wait_until="networkidle")
                        page.wait_for_selector('[data-concept-sim="fleet-runway"][data-sim-ready="true"]')
                        _assert_no_overflow(page, f"{tag}-fleet-runway")
                        _set_range_value(page, '[data-sim-slider="runway-betas"]', 5)
                        _set_range_value(page, '[data-sim-slider="runway-local"]', 0)
                        assert "Will Exhaust Early" in page.locator(".concept-sim").inner_text()
                        _set_range_value(page, '[data-sim-slider="runway-betas"]', 2)
                        _set_range_value(page, '[data-sim-slider="runway-local"]', 80)
                        assert "Safe Pace" in page.locator(".concept-sim").inner_text()

                        # 5. Bead DAG State Flow (/docs/concepts/tasks-beads)
                        page.goto(f"{base}/docs/concepts/tasks-beads", wait_until="networkidle")
                        page.wait_for_selector('[data-concept-sim="bead-dag"][data-sim-ready="true"]')
                        _assert_no_overflow(page, f"{tag}-bead-dag")
                        page.locator('[data-dag-preset="Mid-Sprint Blocker"]').click()
                        assert "STATUS: BLOCKED" in page.locator(".sim-callout").inner_text()
                        page.locator('[data-dag-preset="All Green Rollup"]').click()
                        assert "100%" in page.locator(".concept-sim").inner_text()
                        assert "closed" in page.locator(".sim-stats-grid").inner_text().lower()
                        page.locator('[data-dag-node-btn="b4"]').click()
                        assert "Playwright E2E: open" in page.locator('[data-dag-node-btn="b4"]').inner_text()
                        # Keyboard Enter on SVG Bead node preserves focus after re-render
                        page.locator('[data-svg-bead="b3"]').focus()
                        page.keyboard.press("Enter")
                        focused_bead = page.evaluate(
                            "() => document.activeElement && document.activeElement.getAttribute('data-svg-bead')"
                        )
                        assert focused_bead == "b3", f"{tag}: focus lost after SVG bead activation: {focused_bead!r}"

                        # 6. Permissions & Guardrails Simulator v2 — Gate 0 hierarchy flow
                        #    (/docs/concepts/permissions-guardrails, wp-643.20)
                        page.goto(f"{base}/docs/concepts/permissions-guardrails", wait_until="networkidle")
                        page.wait_for_selector('[data-concept-sim="permission-router"][data-sim-ready="true"]')
                        _assert_no_overflow(page, f"{tag}-permission-router")
                        sim = page.locator('[data-concept-sim="permission-router"]')
                        # Five paradigm tabs, Autonomous In-Fence selected by default
                        assert sim.locator(".pg-mode-btn").count() == 5
                        assert sim.locator('[data-pg-mode="autonomous"]').get_attribute("aria-selected") == "true"
                        # Speed slider spans 0.20x-1.00x with a 0.55x default and live readout
                        speed = sim.locator("[data-pg-speed-slider]")
                        assert speed.get_attribute("min") == "0.2"
                        assert speed.get_attribute("max") == "1.0"
                        assert speed.get_attribute("step") == "0.05"
                        assert speed.input_value() == "0.55"
                        assert sim.locator("[data-pg-speed-val]").inner_text() == "0.55x"
                        speed.evaluate(
                            "(el) => { el.value = '0.8'; el.dispatchEvent(new Event('input', { bubbles: true })); }"
                        )
                        assert sim.locator("[data-pg-speed-val]").inner_text() == "0.80x"
                        # Strict CSP: the JS-mounted simulator adds zero inline styles / scripts
                        assert page.evaluate(
                            "() => document.querySelectorAll('[data-concept-sim=\"permission-router\"] [style],"
                            " [data-concept-sim=\"permission-router\"] script').length"
                        ) == 0
                        # Pause first: mode-tab swaps are synchronous, and pausing freezes the
                        # animation engine so the scorecard assertions below stay deterministic
                        sim.locator("[data-pg-toggle-play]").click()
                        assert sim.locator("[data-pg-toggle-play]").inner_text() == "Resume"
                        sim.locator("[data-pg-reset]").click()
                        assert sim.locator('[data-pg-stat="clean"]').inner_text() == "0"
                        assert sim.locator('[data-pg-stat="stalls"]').inner_text() == "0"
                        assert sim.locator('[data-pg-stat="rules"]').inner_text() == "0"
                        # Mode tabs swap gate copy, probe sets and hierarchy labels
                        sim.locator('[data-pg-mode="strict"]').click()
                        assert sim.locator('[data-pg-mode="strict"]').get_attribute("aria-selected") == "true"
                        assert "STRICT ALLOW-LIST" in sim.locator("[data-pg-gate-kicker]").text_content()
                        assert sim.locator(".pg-probe-btn").count() == 8
                        sim.locator('[data-pg-mode="alpha_init"]').click()
                        assert sim.locator(".pg-probe-btn").count() == 7
                        assert sim.locator("[data-pg-node-alpha-tag]").text_content() == "SELF-INIT"
                        sim.locator('[data-pg-mode="yolo"]').click()
                        assert "GATE 0 REMOVED" in sim.locator("[data-pg-gate-kicker]").text_content()
                        assert sim.locator('[data-pg-stat="wall"]').inner_text() == "0"
                        sim.locator('[data-pg-mode="human_only"]').click()
                        assert "HUMAN-ONLY LOCKDOWN" in sim.locator("[data-pg-gate-kicker]").text_content()
                        sim.locator('[data-pg-mode="autonomous"]').click()
                        assert sim.locator("[data-pg-gate-kicker]").text_content().startswith(
                            "GATE 0 PRETOOLUSE HOOK · AUTONOMOUS IN-FENCE"
                        )
                        # Resume: Play/Pause label flips back and the live engine audits the
                        # opening wave — a first-pass 200 AUTO and a 403 Tier-3 block
                        sim.locator("[data-pg-toggle-play]").click()
                        assert sim.locator("[data-pg-toggle-play]").inner_text() == "Pause"
                        page.wait_for_function(
                            "() => { const el = document.querySelector('[data-pg-audit-feed]');"
                            " return el !== null && el.textContent.includes('200 AUTO'); }",
                            timeout=20000,
                        )
                        page.wait_for_function(
                            "() => { const el = document.querySelector('[data-pg-audit-feed]');"
                            " return el !== null && el.textContent.includes('403 BLOCKED'); }",
                            timeout=20000,
                        )

                    # B. Verify all 7 companion inline editorial SVG diagrams render crisply (desktop light)
                    if vp_name == "desktop":
                        for c_slug in COMPANION_DIAGRAM_SLUGS:
                            page.goto(f"{base}/docs/concepts/{c_slug}", wait_until="networkidle")
                            _assert_no_overflow(page, f"desktop-light-diagram-{c_slug}")
                            svg_box = page.locator("figure.concept-diagram-figure svg").first.bounding_box()
                            assert svg_box is not None and svg_box["width"] > 240 and svg_box["height"] > 100, (
                                f"Editorial SVG did not render with valid dimensions on {c_slug}: {svg_box}"
                            )

                    assert console_errors == [], f"{vp_name}: console errors: {console_errors}"
                    assert page_errors == [], f"{vp_name}: page errors: {page_errors}"
                    assert bad_responses == [], f"{vp_name}: HTTP >=400 / failed: {bad_responses}"
                    context.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
