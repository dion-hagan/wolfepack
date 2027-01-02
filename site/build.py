#!/usr/bin/env python3
"""WolfePack Public Website Static Build Pipeline (`site/build.py`).

Zero-dependency Python 3.13 compiler that transforms `docs/wiki/*.md` and
`docs/wiki/assets/*` directly into `site/dist/` with:
  - High-craft Mid-Century Nocturnal Editorial landing page (`/`)
  - Complete `/blog` index + all Engineering Blog posts (`/blog/<slug>`)
  - Complete `/docs` index + all 9 Wiki Architecture Docs (`/docs/<slug>`)
  - `/founder` origin story: eight years of Airbnb Production Infrastructure -> ADLC
  - All 50 self-hosted assets copied to `/assets/<file>`
  - Canonical SEO (`<link rel="canonical">`, OpenGraph, Twitter cards),
    `/sitemap.xml`, `/robots.txt`, RSS `/blog/feed.xml`, and client-side
    `/search-index.json` driven by `SITE_BASE_URL` (default `https://wolfepack.dev`)
  - Sticky/collapsible Table of Contents, copyable code blocks, prev/next nav
  - `manifest.json` catalog consumed by `/` and `site/server.py`
  - Strict sanitization + post-build verification: zero broken assets, zero broken
    internal links, and zero `raw.githubusercontent.com` or private
    `github.com/dion-hagan/<other>` references anywhere in generated output
    (while allowing the public `github.com/dion-hagan/wolfepack` repo link).
"""

from __future__ import annotations

import argparse
import hashlib
import html
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.parse
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from email.utils import format_datetime
from typing import Any, Callable, Sequence


REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_WIKI_DIR = REPO_ROOT / "docs" / "wiki"
DEFAULT_STATIC_DIR = pathlib.Path(__file__).resolve().parent / "static"
DEFAULT_CONCEPTS_DIR = pathlib.Path(__file__).resolve().parent / "concepts"
DEFAULT_OUT_DIR = pathlib.Path(__file__).resolve().parent / "dist"
DEFAULT_SITE_BASE_URL = "https://wolfepack.dev"
DEFAULT_TICKER_BASELINE_PATH = pathlib.Path(__file__).resolve().parent / "ticker-baseline.json"
DEFAULT_TICKER_SINCE_ISO = "2026-12-17T04:17:32Z"

# Founder Mode Phase 1 (wp-643.39): editable user-facing copy for the /, /founder and
# /charter pages lives in JSON files under site/content/. The build stamps every
# editable element with data-copy-key / data-copy-mode attributes and emits
# copy-manifest.json (schema wolfepack-copy-manifest.v1) mapping each full key to its
# content file, page, key and mode for Phase 2 server-side editing & validation.
DEFAULT_CONTENT_DIR = REPO_ROOT / "site" / "content"
COPY_SCHEMA_ID = "wolfepack-copy-manifest.v1"
COPY_PAGES = ("landing", "founder", "charter")

# Deterministic publication dates (ISO YYYY-MM-DD) so builds inside Docker without .git
# remain reproducible for SEO metadata, sitemap <lastmod>, and RSS <pubDate>.
_STORY_PUBLISH_DATES: dict[str, str] = {
    "01": "2026-12-01",
    "02": "2026-12-02",
    "03": "2026-12-03",
    "04": "2026-12-04",
    "05": "2026-12-05",
    "06": "2026-12-06",
    "07": "2026-12-07",
    "08": "2026-12-08",
    "09": "2026-12-09",
    "10": "2026-12-12",
    "11": "2026-12-15",
    "12": "2026-12-18",
    "13": "2026-12-20",
    "14": "2026-12-21",
    "15": "2026-12-21",
    "16": "2026-12-28",
    "17": "2026-12-28",
    "18": "2026-12-28",
    "19": "2026-12-28",
    "20": "2026-12-28",
    "21": "2026-12-29",
    "22": "2026-12-29",
    "23": "2026-12-29",
    "24": "2026-12-31",
}
_DEFAULT_DOC_UPDATED_DATE = "2026-12-20"

# Unicode dash/hyphen characters used in wiki filenames and links
_DASH_TRANSLATION = str.maketrans({
    "\u2010": "-",  # HYPHEN
    "\u2011": "-",  # NON-BREAKING HYPHEN
    "\u2012": "-",  # FIGURE DASH
    "\u2013": "-",  # EN DASH
    "\u2014": "-",  # EM DASH
    "\u2015": "-",  # HORIZONTAL BAR
    "\u2212": "-",  # MINUS SIGN
})

_FORBIDDEN_OUTPUT_RE = re.compile(
    r"raw\.githubusercontent\.com|github\.com/dion-hagan/(?!wolfepack(?:/|$|[?#\"'\s<>\)\]]))",
    re.IGNORECASE,
)

_GITHUB_CLONE_LINE_RE = re.compile(
    r"^(\s*)git\s+clone\s+https?://(?:www\.)?github\.com/dion-hagan/wolfepack(?:\.git)?[^\n]*$",
    re.IGNORECASE | re.MULTILINE,
)

_GITHUB_RELEASE_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(https?://(?:www\.)?github\.com/dion-hagan/wolfepack/releases[^\)]*\)",
    re.IGNORECASE,
)

_GITHUB_REPO_LINK_RE = re.compile(
    r"\[([^\]]+)\]\(https?://(?:www\.)?github\.com/dion-hagan/wolfepack[^\)]*\)",
    re.IGNORECASE,
)

_GITHUB_RAW_ASSET_RE = re.compile(
    r"https?://raw\.githubusercontent\.com/[^\s\)\"'>]*/([^/\s\)\"'>]+)",
    re.IGNORECASE,
)

_GITHUB_BARE_URL_RE = re.compile(
    r"https?://(?:www\.)?github\.com/dion-hagan/wolfepack[^\s\)\"'>]*",
    re.IGNORECASE,
)


@dataclass
class BlogPost:
    number: str
    slug: str
    route: str
    title: str
    section: str
    category: str
    reading_time: str
    summary: str
    hero_image: str
    diagram_image: str
    source_file: str
    word_count: int = 0
    published_date: str = ""
    published_label: str = ""
    author: str = "Sara · Den Lead"


@dataclass
class DocPage:
    order: int
    slug: str
    route: str
    title: str
    group: str
    summary: str
    diagram_image: str
    source_file: str
    word_count: int = 0
    reading_time: str = ""
    updated_date: str = _DEFAULT_DOC_UPDATED_DATE


@dataclass
class ConceptGroup:
    key: str
    title: str
    kicker: str
    description: str


@dataclass
class ConceptPage:
    order: int
    slug: str
    route: str
    title: str
    group_key: str
    group: str
    summary: str
    visual_kind: str
    visual_id: str
    visual_focus: str
    visual_label: str
    source_file: str
    glance: list[dict[str, str]] = field(default_factory=list)
    related_concepts: list[str] = field(default_factory=list)
    related_reading: list[dict[str, str]] = field(default_factory=list)
    word_count: int = 0
    reading_time: str = ""
    updated_date: str = _DEFAULT_DOC_UPDATED_DATE


@dataclass
class BuildResult:
    out_dir: pathlib.Path
    posts: list[BlogPost] = field(default_factory=list)
    docs: list[DocPage] = field(default_factory=list)
    concepts: list[ConceptPage] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)
    pages_written: int = 0
    base_url: str = DEFAULT_SITE_BASE_URL


def normalize_base_url(raw: str | None = None) -> str:
    """Normalize and validate the canonical site base URL (default: https://wolfepack.dev)."""
    candidate = raw if raw is not None else os.environ.get("SITE_BASE_URL", DEFAULT_SITE_BASE_URL)
    cleaned = (candidate or "").strip().rstrip("/")
    if not cleaned:
        cleaned = DEFAULT_SITE_BASE_URL
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid SITE_BASE_URL: {candidate!r}")
    # Preserve optional base path without trailing slash, drop query/fragment
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def absolute_url(base_url: str, path: str) -> str:
    """Join canonical `base_url` with a site-relative path cleanly without double slashes."""
    if path.startswith(("http://", "https://")):
        return path
    base = base_url.rstrip("/")
    if not path or path == "/":
        return f"{base}/"
    return f"{base}/{path.lstrip('/')}"


def _format_iso_date_label(iso_date: str) -> str:
    try:
        dt = datetime.strptime(iso_date, "%Y-%m-%d")
        return dt.strftime("%b %d, %Y").replace(" 0", " ")
    except ValueError:
        return iso_date


def _format_rfc2822_date(iso_date: str) -> str:
    try:
        dt = datetime.strptime(iso_date, "%Y-%m-%d").replace(
            hour=16, minute=0, second=0, tzinfo=timezone.utc
        )
    except ValueError:
        dt = datetime(2026, 12, 20, 16, 0, 0, tzinfo=timezone.utc)
    return format_datetime(dt, usegmt=True)


def normalize_wiki_key(name: str) -> str:
    """Normalize a wiki filename stem or internal link target for reliable matching."""
    key = unicodedata.normalize("NFKC", name.strip())
    if key.lower().endswith(".md"):
        key = key[:-3]
    key = key.translate(_DASH_TRANSLATION)
    key = re.sub(r"[^a-zA-Z0-9]+", "-", key).strip("-").lower()
    return key


def slugify(text: str) -> str:
    """Convert any title or filename stem into a clean ASCII URL slug."""
    cleaned = unicodedata.normalize("NFKC", text).translate(_DASH_TRANSLATION)
    cleaned = cleaned.replace("$0", "0-dollar")
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", cleaned).strip("-").lower()
    return cleaned or "page"


def strip_markdown_inline(text: str) -> str:
    """Strip inline markdown syntax to obtain clean plain text for summaries/meta."""
    s = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", text)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"\*([^*]+)\*", r"\1", s)
    s = re.sub(r"~~([^~]+)~~", r"\1", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def sanitize_github_references(md_text: str) -> str:
    """Rewrite or remove all GitHub repo / raw.githubusercontent URLs before rendering."""
    text = _GITHUB_RAW_ASSET_RE.sub(r"/assets/\1", md_text)
    text = _GITHUB_RELEASE_LINK_RE.sub(r"[Early Access Releases](/#early-access)", text)
    text = _GITHUB_REPO_LINK_RE.sub(r"[\1](/#early-access)", text)
    text = _GITHUB_CLONE_LINE_RE.sub(
        r"\1# Early Access bundle (delivered upon invitation)", text
    )
    text = _GITHUB_BARE_URL_RE.sub("/#early-access", text)
    return text


def resolve_asset_url(src: str) -> str:
    """Normalize wiki asset image paths to self-hosted `/assets/<filename>`."""
    cleaned = src.strip()
    raw_match = _GITHUB_RAW_ASSET_RE.match(cleaned)
    if raw_match:
        return f"/assets/{raw_match.group(1)}"
    if cleaned.startswith("./assets/"):
        return f"/assets/{cleaned[len('./assets/'):]}"
    if cleaned.startswith("assets/"):
        return f"/assets/{cleaned[len('assets/'):]}"
    if cleaned.startswith("/assets/"):
        return cleaned
    return cleaned


def resolve_link_url(href: str, route_map: dict[str, str]) -> str:
    """Rewrite internal wiki links to `/blog/<slug>`, `/docs/<slug>`, or `/blog`."""
    cleaned = href.strip()
    if not cleaned:
        return "#"
    if cleaned.startswith(("#", "/")):
        return cleaned
    scheme_m = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*):", cleaned)
    if scheme_m:
        scheme = scheme_m.group(1).lower()
        if scheme == "mailto":
            return cleaned
        if scheme not in ("http", "https"):
            return "#"
        if _GITHUB_RAW_ASSET_RE.match(cleaned):
            return _GITHUB_RAW_ASSET_RE.sub(r"/assets/\1", cleaned)
        if re.match(r"https?://(?:www\.)?github\.com/dion-hagan/wolfepack", cleaned, re.I):
            return "/#early-access"
        return cleaned

    target, sep, frag = cleaned.partition("#")
    key = normalize_wiki_key(target)
    if key in route_map:
        dest = route_map[key]
        return f"{dest}#{frag}" if sep and frag else dest
    if target.startswith("assets/") or target.startswith("./assets/"):
        return resolve_asset_url(target)
    return cleaned


def render_inline(text: str, route_map: dict[str, str]) -> str:
    """Render inline markdown (code spans, images, links, bold, italic, strike)."""
    placeholders: list[str] = []

    def stash(html_fragment: str) -> str:
        idx = len(placeholders)
        placeholders.append(html_fragment)
        return f"\x00PH{idx}\x00"

    # 1. Inline code spans first so inner markdown is never parsed
    def repl_code(m: re.Match[str]) -> str:
        return stash(f"<code>{html.escape(m.group(1))}</code>")

    out = re.sub(r"`([^`\n]+)`", repl_code, text)

    # 2. Inline images
    def repl_img(m: re.Match[str]) -> str:
        alt = html.escape(m.group(1), quote=True)
        src = html.escape(resolve_asset_url(m.group(2)), quote=True)
        return stash(f'<img src="{src}" alt="{alt}" loading="lazy" decoding="async">')

    out = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", repl_img, out)

    # 3. Links (allow inline formatting / stashed code inside link text)
    def repl_link(m: re.Match[str]) -> str:
        label_raw = m.group(1)
        href = resolve_link_url(m.group(2), route_map)
        label_html = _render_emphasis(html.escape(label_raw))
        for i, frag in enumerate(placeholders):
            label_html = label_html.replace(f"\x00PH{i}\x00", frag)
        attrs = ""
        if href.startswith("http://") or href.startswith("https://"):
            attrs = ' target="_blank" rel="noopener noreferrer"'
        return stash(f'<a href="{html.escape(href, quote=True)}"{attrs}>{label_html}</a>')

    out = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", repl_link, out)

    # 4. Escape remaining text, then apply bold / italic / strikethrough
    out = _render_emphasis(html.escape(out))

    # 5. Restore stashed inline elements
    for i, frag in enumerate(placeholders):
        out = out.replace(f"\x00PH{i}\x00", frag)

    return out


def _render_emphasis(escaped: str) -> str:
    out = re.sub(r"\*\*([^\n*]+?)\*\*", r"<strong>\1</strong>", escaped)
    out = re.sub(r"~~([^\n~]+?)~~", r"<del>\1</del>", out)
    out = re.sub(r"(?<!\*)\*([^\n*]+?)\*(?!\*)", r"<em>\1</em>", out)
    return out


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _is_table_sep(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped:
        return False
    cells = _split_table_row(stripped)
    return bool(cells) and all(bool(re.match(r"^:?-{3,}:?$", c)) for c in cells)


def _wrap_svg_lines(text: str, max_chars: int) -> list[str]:
    """Split explicit `<br/>` breaks and wrap long lines cleanly for SVG labels."""
    raw_parts = re.split(r"<br\s*/?>", text, flags=re.IGNORECASE)
    lines: list[str] = []
    for part in raw_parts:
        words = part.strip().split()
        if not words:
            continue
        cur = words[0]
        for w in words[1:]:
            if len(cur) + 1 + len(w) <= max_chars:
                cur += " " + w
            else:
                lines.append(cur)
                cur = w
        lines.append(cur)
    return lines or [""]


def _render_svg_text_block(
    x: float,
    y_center: float,
    lines: list[str],
    *,
    font_size: float = 12.5,
    line_height: float = 16.5,
    fill: str = "#f3ece4",
    font_weight: str = "500",
    anchor: str = "middle",
    font_family: str = "system-ui, -apple-system, 'Segoe UI', Roboto, sans-serif",
) -> str:
    total_h = (len(lines) - 1) * line_height
    start_y = y_center - total_h / 2.0 + font_size * 0.34
    tspans = "".join(
        f'<tspan x="{x:.1f}" y="{start_y + idx * line_height:.1f}">{html.escape(ln)}</tspan>'
        for idx, ln in enumerate(lines)
    )
    return (
        f'<text text-anchor="{anchor}" fill="{fill}" font-size="{font_size}" '
        f'font-weight="{font_weight}" font-family="{font_family}">{tspans}</text>'
    )


def _render_mermaid_sequence_svg(lines: list[str], marker_prefix: str) -> str:
    participants: list[tuple[str, str]] = []
    part_index: dict[str, int] = {}
    events: list[dict[str, Any]] = []
    alt_stack: list[dict[str, Any]] = []
    completed_alts: list[dict[str, Any]] = []

    def ensure_part(pid: str, label: str | None = None) -> None:
        if pid not in part_index:
            part_index[pid] = len(participants)
            participants.append((pid, label or pid))

    for raw in lines[1:]:
        s = raw.strip()
        if not s or s.startswith("%%"):
            continue
        pm = re.match(r"^participant\s+([A-Za-z0-9_]+)(?:\s+as\s+(.+))?$", s)
        if pm:
            ensure_part(pm.group(1), (pm.group(2) or pm.group(1)).strip())
            continue
        if s.lower().startswith("alt "):
            alt_stack.append({"branches": [{"label": s[4:].strip(), "start_idx": len(events)}]})
            continue
        if s.lower().startswith("else"):
            if alt_stack:
                lbl = s[4:].strip() or "else"
                alt_stack[-1]["branches"].append({"label": lbl, "start_idx": len(events)})
            continue
        if s.lower() == "end":
            if alt_stack:
                blk = alt_stack.pop()
                blk["end_idx"] = len(events)
                completed_alts.append(blk)
            continue
        nm = re.match(r"^Note\s+over\s+([A-Za-z0-9_]+)\s*:\s*(.+)$", s, re.IGNORECASE)
        if nm:
            ensure_part(nm.group(1))
            events.append({"kind": "note", "target": nm.group(1), "text": nm.group(2).strip()})
            continue
        mm = re.match(r"^([A-Za-z0-9_]+)\s*(-->>|->>|-->|->)\s*([A-Za-z0-9_]+)\s*:\s*(.+)$", s)
        if mm:
            src, arrow, dst, msg = mm.group(1), mm.group(2), mm.group(3), mm.group(4).strip()
            ensure_part(src)
            ensure_part(dst)
            events.append({
                "kind": "msg",
                "src": src,
                "dst": dst,
                "dashed": arrow.startswith("--"),
                "text": msg,
            })

    if not participants:
        return ""

    num_p = len(participants)
    width = 900.0
    margin_x = 96.0
    span_x = width - 2 * margin_x
    col_xs = [
        margin_x + (span_x * i / max(1, num_p - 1)) if num_p > 1 else width / 2.0
        for i in range(num_p)
    ]
    box_w = min(188.0, (span_x / max(1, num_p - 1)) - 18.0) if num_p > 1 else 210.0
    header_y = 26.0
    header_h = 48.0

    # Assign vertical slots to events
    event_ys: list[float] = []
    cur_y = header_y + header_h + 36.0
    branch_starts: dict[int, list[str]] = {}
    for blk in completed_alts:
        for b in blk["branches"]:
            branch_starts.setdefault(b["start_idx"], []).append(b["label"])

    for idx, ev in enumerate(events):
        if idx in branch_starts:
            cur_y += 28.0
        event_ys.append(cur_y)
        wrapped = _wrap_svg_lines(ev["text"], 46 if ev["kind"] == "msg" else 34)
        ev["lines"] = wrapped
        step = 48.0 + max(0, len(wrapped) - 1) * 16.0
        if ev["kind"] == "msg" and ev["src"] == ev["dst"]:
            step += 16.0
        cur_y += step

    footer_y = cur_y + 20.0
    height = footer_y + header_h + 26.0

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width:.0f} {height:.0f}" '
        'role="img" aria-label="Architecture sequence diagram">',
        "<title>WolfePack Architecture Sequence Diagram</title>",
        "<defs>"
        f'<marker id="{marker_prefix}-solid" viewBox="0 0 10 10" refX="8.5" refY="5" '
        'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        '<path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="#e89c52"/></marker>'
        f'<marker id="{marker_prefix}-dashed" viewBox="0 0 10 10" refX="8.5" refY="5" '
        'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        '<path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="#6bc48c"/></marker>'
        "</defs>",
        f'<rect width="{width:.0f}" height="{height:.0f}" rx="16" fill="#181512" '
        'stroke="rgba(243,236,228,0.14)" stroke-width="1"/>',
    ]

    # Alt/else containers behind lifelines
    for blk in completed_alts:
        branches = blk["branches"]
        end_idx = blk["end_idx"]
        if not branches or end_idx <= branches[0]["start_idx"]:
            continue
        top_y = event_ys[branches[0]["start_idx"]] - 32.0
        bot_y = (event_ys[end_idx - 1] + 28.0) if end_idx - 1 < len(event_ys) else footer_y - 12.0
        parts.append(
            f'<rect x="26" y="{top_y:.1f}" width="{width - 52:.1f}" height="{bot_y - top_y:.1f}" '
            'rx="10" fill="rgba(100,189,214,0.06)" stroke="rgba(100,189,214,0.45)" '
            'stroke-width="1.2" stroke-dasharray="5 4"/>'
        )
        for b_idx, br in enumerate(branches):
            if br["start_idx"] >= len(event_ys):
                continue
            by = event_ys[br["start_idx"]] - 32.0
            if b_idx > 0:
                parts.append(
                    f'<line x1="26" y1="{by:.1f}" x2="{width - 26:.1f}" y2="{by:.1f}" '
                    'stroke="rgba(100,189,214,0.42)" stroke-width="1" stroke-dasharray="4 4"/>'
                )
            tag = ("ALT · " if b_idx == 0 else "ELSE · ") + br["label"]
            pill_w = min(width - 80.0, max(120.0, len(tag) * 6.8 + 24.0))
            parts.append(
                f'<rect x="34" y="{by + 4:.1f}" width="{pill_w:.1f}" height="20" rx="6" '
                'fill="#1b2528" stroke="rgba(100,189,214,0.5)" stroke-width="1"/>'
            )
            parts.append(
                _render_svg_text_block(
                    44.0,
                    by + 14.0,
                    [tag],
                    font_size=10.5,
                    fill="#64bdd6",
                    font_weight="600",
                    anchor="start",
                    font_family="ui-monospace, Menlo, Consolas, monospace",
                )
            )

    # Lifelines & participant header/footer boxes
    for idx, (_pid, label) in enumerate(participants):
        cx = col_xs[idx]
        parts.append(
            f'<line x1="{cx:.1f}" y1="{header_y + header_h:.1f}" x2="{cx:.1f}" y2="{footer_y:.1f}" '
            'stroke="rgba(243,236,228,0.22)" stroke-width="1.3" stroke-dasharray="4 4"/>'
        )
        p_lines = _wrap_svg_lines(label, 22)
        for box_y in (header_y, footer_y):
            parts.append(
                f'<rect x="{cx - box_w / 2:.1f}" y="{box_y:.1f}" width="{box_w:.1f}" height="{header_h:.1f}" '
                'rx="10" fill="#241f1a" stroke="#e89c52" stroke-width="1.3"/>'
            )
            parts.append(
                _render_svg_text_block(
                    cx, box_y + header_h / 2.0, p_lines, font_size=12.0, line_height=15.0, font_weight="600"
                )
            )

    # Messages & notes
    for idx, ev in enumerate(events):
        y = event_ys[idx]
        ev_lines = ev["lines"]
        if ev["kind"] == "note":
            cx = col_xs[part_index[ev["target"]]]
            nw = min(310.0, max(190.0, max(len(l) for l in ev_lines) * 6.8 + 26.0))
            nh = max(30.0, len(ev_lines) * 16.0 + 14.0)
            nx = max(36.0, min(width - 36.0 - nw, cx - nw / 2.0))
            parts.append(
                f'<rect x="{nx:.1f}" y="{y - nh / 2:.1f}" width="{nw:.1f}" height="{nh:.1f}" '
                'rx="8" fill="#1a261f" stroke="#6bc48c" stroke-width="1.1"/>'
            )
            parts.append(
                _render_svg_text_block(
                    nx + nw / 2.0, y, ev_lines, font_size=11.5, line_height=15.0, fill="#bfe8ce"
                )
            )
            continue

        x1 = col_xs[part_index[ev["src"]]]
        x2 = col_xs[part_index[ev["dst"]]]
        dashed = bool(ev["dashed"])
        stroke = "#6bc48c" if dashed else "#e89c52"
        dash_attr = ' stroke-dasharray="6 4"' if dashed else ""
        marker_id = f"{marker_prefix}-dashed" if dashed else f"{marker_prefix}-solid"

        if x1 == x2:
            loop_w = 46.0
            loop_h = 26.0
            parts.append(
                f'<path d="M {x1:.1f} {y - 4:.1f} H {x1 + loop_w:.1f} V {y + loop_h:.1f} H {x1 + 6:.1f}" '
                f'fill="none" stroke="{stroke}" stroke-width="1.8"{dash_attr} marker-end="url(#{marker_id})"/>'
            )
            parts.append(
                _render_svg_text_block(
                    x1 + loop_w + 10.0,
                    y + loop_h / 2.0,
                    ev_lines,
                    font_size=11.5,
                    line_height=15.0,
                    fill="#f3ece4",
                    anchor="start",
                )
            )
        else:
            dx = 8.0 if x2 > x1 else -8.0
            parts.append(
                f'<line x1="{x1:.1f}" y1="{y + 6:.1f}" x2="{x2 - dx:.1f}" y2="{y + 6:.1f}" '
                f'stroke="{stroke}" stroke-width="1.8"{dash_attr} marker-end="url(#{marker_id})"/>'
            )
            mid_x = (x1 + x2) / 2.0
            lbl_w = min(abs(x2 - x1) + 180.0, max(120.0, max(len(l) for l in ev_lines) * 6.7 + 18.0))
            lbl_h = len(ev_lines) * 15.0 + 6.0
            lx = max(36.0 + lbl_w / 2.0, min(width - 36.0 - lbl_w / 2.0, mid_x))
            parts.append(
                f'<rect x="{lx - lbl_w / 2:.1f}" y="{y - lbl_h + 2:.1f}" width="{lbl_w:.1f}" '
                f'height="{lbl_h:.1f}" rx="5" fill="#181512" fill-opacity="0.92"/>'
            )
            parts.append(
                _render_svg_text_block(
                    lx,
                    y - lbl_h / 2.0 + 2.0,
                    ev_lines,
                    font_size=11.5,
                    line_height=15.0,
                    fill="#f3ece4",
                )
            )

    parts.append("</svg>")
    return "\n".join(parts)


def _render_mermaid_flowchart_svg(lines: list[str], marker_prefix: str) -> str:
    header_m = re.match(r"^(?:flowchart|graph)\s+(LR|RL|TD|TB)\b", lines[0].strip(), re.IGNORECASE)
    direction = (header_m.group(1).upper() if header_m else "LR")
    is_lr = direction in ("LR", "RL")

    nodes: dict[str, dict[str, Any]] = {}
    node_order: list[str] = []
    edges: list[dict[str, Any]] = []

    def upsert_node(nid: str, label: str | None = None, shape: str | None = None) -> None:
        if nid not in nodes:
            nodes[nid] = {"id": nid, "label": label or nid, "shape": shape or "rect"}
            node_order.append(nid)
        else:
            if label:
                nodes[nid]["label"] = label
            if shape:
                nodes[nid]["shape"] = shape

    node_token_re = re.compile(
        r'^([A-Za-z0-9_]+)(?:\["([^"]*)"\]|\{"([^"]*)"\}|\("([^"]*)"\)|\[([^\]]*)\])?$'
    )
    edge_re = re.compile(
        r"^(.*?)\s+(?:--\s*\"([^\"]+)\"\s*-->|-\.\s*\"([^\"]+)\"\s*\.->|(-->)|(-\.->))\s+(.*)$"
    )

    def parse_node_token(tok: str) -> str | None:
        m = node_token_re.match(tok.strip())
        if not m:
            return None
        nid = m.group(1)
        if m.group(2) is not None:
            upsert_node(nid, m.group(2), "rect")
        elif m.group(3) is not None:
            upsert_node(nid, m.group(3), "diamond")
        elif m.group(4) is not None:
            upsert_node(nid, m.group(4), "round")
        elif m.group(5) is not None:
            upsert_node(nid, m.group(5), "rect")
        else:
            upsert_node(nid)
        return nid

    for raw in lines[1:]:
        s = raw.strip()
        if not s or s.startswith("%%"):
            continue
        em = edge_re.match(s)
        if em:
            left_raw = em.group(1).strip()
            lbl_solid = em.group(2)
            lbl_dash = em.group(3)
            is_dash = bool(lbl_dash is not None or em.group(5))
            label = (lbl_solid or lbl_dash or "").strip()
            right_raw = em.group(6).strip()
            src_id = parse_node_token(left_raw)
            dst_id = parse_node_token(right_raw)
            if src_id and dst_id:
                edges.append({"src": src_id, "dst": dst_id, "label": label, "dashed": is_dash})
        else:
            parse_node_token(s)

    if not node_order:
        return ""

    # Assign topological rank while ignoring back-edges so loops stay clean
    adj: dict[str, list[str]] = {nid: [] for nid in node_order}
    in_deg: dict[str, int] = {nid: 0 for nid in node_order}
    for e in edges:
        adj[e["src"]].append(e["dst"])
        in_deg[e["dst"]] += 1

    ranks: dict[str, int] = {}
    roots = [nid for nid in node_order if in_deg[nid] == 0] or [node_order[0]]
    for r in roots:
        ranks[r] = 0

    # Iterative longest-path relaxation capped by len(node_order) to break cycles safely
    for _ in range(len(node_order)):
        changed = False
        for e in edges:
            u, v = e["src"], e["dst"]
            if u not in ranks:
                continue
            # Treat edge back to an already-earlier rank ancestor as a back-edge
            if v in ranks and ranks[v] <= ranks[u] and e["src"] != roots[0] and v in roots:
                continue
            cand = ranks[u] + 1
            if cand < len(node_order) and (v not in ranks or cand > ranks[v]):
                ranks[v] = cand
                changed = True
        if not changed:
            break
    for nid in node_order:
        ranks.setdefault(nid, 0)

    layers_map: dict[int, list[str]] = {}
    for nid in node_order:
        layers_map.setdefault(ranks[nid], []).append(nid)
    ordered_ranks = sorted(layers_map.keys())

    width = 900.0
    positions: dict[str, tuple[float, float, float, float]] = {}  # nid -> (cx, cy, w, h)

    if is_lr:
        # Wrap long linear LR chains (> 4 columns) cleanly into 2 rows so every box stays readable
        if len(ordered_ranks) > 4 and all(len(layers_map[r]) == 1 for r in ordered_ranks):
            cols = 4
            box_w = 186.0
            gap_x = 32.0
            gap_y = 66.0
            total_row_w = cols * box_w + (cols - 1) * gap_x
            start_x = (width - total_row_w) / 2.0
            cur_y = 38.0
            row_heights: dict[int, float] = {}
            for r_idx, r in enumerate(ordered_ranks):
                nid = layers_map[r][0]
                n_lines = _wrap_svg_lines(nodes[nid]["label"], 24)
                nodes[nid]["lines"] = n_lines
                h = max(62.0, len(n_lines) * 16.5 + 24.0)
                row = r_idx // cols
                row_heights[row] = max(row_heights.get(row, 62.0), h)
            y_offsets: dict[int, float] = {}
            for row in sorted(row_heights):
                y_offsets[row] = cur_y + row_heights[row] / 2.0
                cur_y += row_heights[row] + gap_y
            for r_idx, r in enumerate(ordered_ranks):
                nid = layers_map[r][0]
                row = r_idx // cols
                col = r_idx % cols
                cx = start_x + col * (box_w + gap_x) + box_w / 2.0
                cy = y_offsets[row]
                positions[nid] = (cx, cy, box_w, row_heights[row])
            height = cur_y - gap_y + 38.0
        else:
            num_cols = len(ordered_ranks)
            margin_x = 28.0
            gap_x = 34.0
            box_w = min(204.0, (width - 2 * margin_x - (num_cols - 1) * gap_x) / max(1, num_cols))
            total_w = num_cols * box_w + (num_cols - 1) * gap_x
            start_x = (width - total_w) / 2.0
            max_rows = max(len(layers_map[r]) for r in ordered_ranks)
            row_h = 84.0
            gap_y = 44.0
            height = max(210.0, 44.0 + max_rows * row_h + (max_rows - 1) * gap_y + 44.0)
            for col_idx, r in enumerate(ordered_ranks):
                col_nodes = layers_map[r]
                cx = start_x + col_idx * (box_w + gap_x) + box_w / 2.0
                col_total_h = len(col_nodes) * row_h + (len(col_nodes) - 1) * gap_y
                start_y = (height - col_total_h) / 2.0
                for row_idx, nid in enumerate(col_nodes):
                    n_lines = _wrap_svg_lines(nodes[nid]["label"], max(16, int(box_w / 8.2)))
                    nodes[nid]["lines"] = n_lines
                    nh = max(62.0, len(n_lines) * 16.0 + 22.0)
                    cy = start_y + row_idx * (row_h + gap_y) + row_h / 2.0
                    positions[nid] = (cx, cy, box_w, nh)
    else:
        # Top-down layout (TD / TB)
        margin_x = 28.0
        gap_x = 20.0
        gap_y = 54.0
        cur_y = 32.0
        for r in ordered_ranks:
            row_nodes = layers_map[r]
            k = len(row_nodes)
            box_w = min(300.0 if k == 1 else 260.0, (width - 2 * margin_x - (k - 1) * gap_x) / max(1, k))
            total_w = k * box_w + (k - 1) * gap_x
            start_x = (width - total_w) / 2.0
            max_h = 56.0
            for nid in row_nodes:
                n_lines = _wrap_svg_lines(nodes[nid]["label"], max(18, int(box_w / 7.8)))
                nodes[nid]["lines"] = n_lines
                max_h = max(max_h, len(n_lines) * 16.0 + 24.0)
            for idx, nid in enumerate(row_nodes):
                cx = start_x + idx * (box_w + gap_x) + box_w / 2.0
                positions[nid] = (cx, cur_y + max_h / 2.0, box_w, max_h)
            cur_y += max_h + gap_y
        height = cur_y - gap_y + 34.0

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width:.0f} {height:.0f}" '
        'role="img" aria-label="Architecture workflow diagram">',
        "<title>WolfePack Architecture Diagram</title>",
        "<defs>"
        f'<marker id="{marker_prefix}-solid" viewBox="0 0 10 10" refX="8.5" refY="5" '
        'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        '<path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="#e89c52"/></marker>'
        f'<marker id="{marker_prefix}-dashed" viewBox="0 0 10 10" refX="8.5" refY="5" '
        'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
        '<path d="M 0 1.2 L 9 5 L 0 8.8 z" fill="#64bdd6"/></marker>'
        "</defs>",
        f'<rect width="{width:.0f}" height="{height:.0f}" rx="16" fill="#181512" '
        'stroke="rgba(243,236,228,0.14)" stroke-width="1"/>',
    ]

    # Edges drawn beneath nodes
    for e in edges:
        sx, sy, sw, sh = positions[e["src"]]
        dx, dy, dw, dh = positions[e["dst"]]
        dashed = bool(e["dashed"])
        stroke = "#64bdd6" if dashed else "#e89c52"
        dash_attr = ' stroke-dasharray="6 4"' if dashed else ""
        marker_id = f"{marker_prefix}-dashed" if dashed else f"{marker_prefix}-solid"

        if not is_lr and dy < sy:
            # Back-edge in TD layout (e.g. loop back to earlier state) routed cleanly along right side
            gutter_x = min(width - 28.0, max(sx + sw / 2.0, dx + dw / 2.0) + 46.0)
            path_d = (
                f"M {sx + sw / 2:.1f} {sy:.1f} "
                f"H {gutter_x:.1f} V {dy:.1f} H {dx + dw / 2 + 4:.1f}"
            )
            lx, ly = gutter_x - 24.0, (sy + dy) / 2.0
        elif is_lr and abs(dy - sy) > 40.0 and dx < sx:
            # Row-wrap elbow from end of row 1 to start of row 2
            mid_y = (sy + dy) / 2.0
            path_d = (
                f"M {sx:.1f} {sy + sh / 2:.1f} V {mid_y:.1f} "
                f"H {dx:.1f} V {dy - dh / 2 - 3:.1f}"
            )
            lx, ly = (sx + dx) / 2.0, mid_y
        elif is_lr and abs(dy - sy) <= 24.0:
            x1 = sx + sw / 2.0
            x2 = dx - dw / 2.0 - 3.0
            path_d = f"M {x1:.1f} {sy:.1f} L {x2:.1f} {dy:.1f}"
            lx, ly = (x1 + x2) / 2.0, sy - 14.0
        elif is_lr:
            x1 = sx + sw / 2.0 if dx > sx else sx
            y1 = sy if dx > sx else (sy + sh / 2.0 if dy > sy else sy - sh / 2.0)
            x2 = dx - dw / 2.0 - 3.0 if dx > sx else dx
            y2 = dy if dx > sx else (dy - dh / 2.0 - 3.0 if dy > sy else dy + dh / 2.0 + 3.0)
            cx_mid = (x1 + x2) / 2.0
            path_d = f"M {x1:.1f} {y1:.1f} C {cx_mid:.1f} {y1:.1f}, {cx_mid:.1f} {y2:.1f}, {x2:.1f} {y2:.1f}"
            lx, ly = cx_mid, (y1 + y2) / 2.0 - 10.0
        else:
            y1 = sy + sh / 2.0
            y2 = dy - dh / 2.0 - 3.0
            cy_mid = (y1 + y2) / 2.0
            path_d = f"M {sx:.1f} {y1:.1f} C {sx:.1f} {cy_mid:.1f}, {dx:.1f} {cy_mid:.1f}, {dx:.1f} {y2:.1f}"
            lx, ly = (sx + dx) / 2.0, cy_mid

        parts.append(
            f'<path d="{path_d}" fill="none" stroke="{stroke}" stroke-width="1.8"{dash_attr} '
            f'marker-end="url(#{marker_id})"/>'
        )
        if e["label"]:
            lbl = e["label"]
            pw = max(36.0, len(lbl) * 6.5 + 16.0)
            px = max(24.0 + pw / 2.0, min(width - 24.0 - pw / 2.0, lx))
            parts.append(
                f'<rect x="{px - pw / 2:.1f}" y="{ly - 10:.1f}" width="{pw:.1f}" height="20" '
                'rx="6" fill="#15120f" stroke="rgba(243,236,228,0.2)" stroke-width="1"/>'
            )
            parts.append(
                _render_svg_text_block(
                    px,
                    ly,
                    [lbl],
                    font_size=10.5,
                    fill="#d4cabd",
                    font_weight="600",
                    font_family="ui-monospace, Menlo, Consolas, monospace",
                )
            )

    # Nodes
    for nid in node_order:
        cx, cy, bw, bh = positions[nid]
        node = nodes[nid]
        is_decision = node["shape"] == "diamond"
        fill = "#1b2528" if is_decision else "#241f1a"
        stroke = "#64bdd6" if is_decision else "#e89c52"
        rx = "22" if is_decision else "10"
        parts.append(
            f'<rect x="{cx - bw / 2:.1f}" y="{cy - bh / 2:.1f}" width="{bw:.1f}" height="{bh:.1f}" '
            f'rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>'
        )
        parts.append(
            _render_svg_text_block(
                cx,
                cy,
                node["lines"],
                font_size=11.8,
                line_height=15.5,
                fill="#f3ece4",
                font_weight="600" if is_decision else "500",
            )
        )

    parts.append("</svg>")
    return "\n".join(parts)


def render_mermaid_svg(mermaid_src: str, diagram_index: int = 1) -> str:
    """Compile a Mermaid `flowchart` or `sequenceDiagram` block into a self-contained SVG."""
    lines = [ln for ln in mermaid_src.replace("\r\n", "\n").splitlines() if ln.strip()]
    if not lines:
        return ""
    first = lines[0].strip().lower()
    prefix = f"mmd-{diagram_index}"
    if first.startswith("sequencediagram"):
        return _render_mermaid_sequence_svg(lines, prefix)
    if first.startswith(("flowchart", "graph")):
        return _render_mermaid_flowchart_svg(lines, prefix)
    return ""


def render_markdown_with_toc(
    md_text: str,
    route_map: dict[str, str],
    *,
    skip_first_h1: bool = False,
    strip_leading_byline: bool = False,
    _collect_toc: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    """Zero-dependency Markdown-to-HTML renderer returning `(html, toc_headings)`."""
    text = sanitize_github_references(md_text).replace("\r\n", "\n")
    lines = text.split("\n")
    n = len(lines)
    i = 0
    out: list[str] = []
    toc: list[dict[str, Any]] = []
    skipped_h1 = False
    stripped_byline = False
    diagram_count = 0
    used_ids: dict[str, int] = {}

    def heading_id(raw_title: str) -> str:
        base = slugify(strip_markdown_inline(raw_title))
        count = used_ids.get(base, 0)
        used_ids[base] = count + 1
        return base if count == 0 else f"{base}-{count + 1}"

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Optional leading italic byline (e.g. `*By 🦊 Sara · Category · 4 min read*`)
        if (
            strip_leading_byline
            and not stripped_byline
            and not out
            and re.match(r"^\*By\s+.+\*$", stripped)
        ):
            stripped_byline = True
            i += 1
            continue

        # Fenced code block (compile `mermaid` diagrams to native inline SVG; wrap code with Copy)
        fence_match = re.match(r"^```([a-zA-Z0-9_+-]*)\s*$", stripped)
        if fence_match:
            lang = fence_match.group(1).lower()
            code_lines: list[str] = []
            i += 1
            while i < n and not re.match(r"^```\s*$", lines[i].strip()):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            raw_code = "\n".join(code_lines)
            if lang == "mermaid":
                diagram_count += 1
                svg_markup = render_mermaid_svg(raw_code, diagram_index=diagram_count)
                if svg_markup:
                    out.append(
                        f'<figure class="diagram-figure mermaid-figure">{svg_markup}</figure>'
                    )
                    continue
            cls = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
            lang_label = html.escape(lang or "text")
            code_html = html.escape(raw_code)
            out.append(
                '<div class="code-block">'
                '<div class="code-block-bar">'
                f'<span class="code-lang">{lang_label}</span>'
                '<button type="button" class="code-copy-btn" data-copy-code '
                'aria-label="Copy code to clipboard">Copy</button>'
                "</div>"
                f"<pre><code{cls}>{code_html}</code></pre>"
                "</div>"
            )
            continue

        # Horizontal rule
        if re.match(r"^(?:---+|\*\*\*+|___+)\s*$", stripped):
            out.append("<hr>")
            i += 1
            continue

        # Heading
        h_match = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", stripped)
        if h_match:
            level = len(h_match.group(1))
            title_raw = h_match.group(2)
            i += 1
            if level == 1 and skip_first_h1 and not skipped_h1:
                skipped_h1 = True
                continue
            hid = heading_id(title_raw)
            if _collect_toc and level in (2, 3):
                toc.append(
                    {
                        "level": level,
                        "id": hid,
                        "text": strip_markdown_inline(title_raw),
                    }
                )
            out.append(
                f'<h{level} id="{html.escape(hid, quote=True)}">'
                f"{render_inline(title_raw, route_map)}</h{level}>"
            )
            continue

        # Standalone image (with optional italic caption line right after)
        img_match = re.match(r"^!\[([^\]]*)\]\(([^)\s]+)\)\s*$", stripped)
        if img_match:
            alt = html.escape(img_match.group(1), quote=True)
            resolved_src = resolve_asset_url(img_match.group(2))
            src = html.escape(resolved_src, quote=True)
            is_svg = resolved_src.lower().endswith(".svg")
            fig_cls = ' class="diagram-figure"' if is_svg else ""
            caption_html = ""
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j < n and re.match(r"^\*(?!\*).+\*$", lines[j].strip()):
                cap_raw = lines[j].strip()[1:-1].strip()
                caption_html = f"<figcaption>{render_inline(cap_raw, route_map)}</figcaption>"
                i = j + 1
            else:
                i += 1
            out.append(
                f'<figure{fig_cls}><img src="{src}" alt="{alt}" loading="lazy" decoding="async">{caption_html}</figure>'
            )
            continue

        # Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            inner, _ = render_markdown_with_toc(
                "\n".join(q_lines), route_map, _collect_toc=False
            )
            out.append(f"<blockquote>{inner}</blockquote>")
            continue

        # Pipe table
        if "|" in stripped and i + 1 < n and _is_table_sep(lines[i + 1]):
            headers = _split_table_row(stripped)
            i += 2
            rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                rows.append(_split_table_row(lines[i]))
                i += 1
            th_html = "".join(f"<th>{render_inline(h, route_map)}</th>" for h in headers)
            body_rows: list[str] = []
            for row in rows:
                padded = row + [""] * max(0, len(headers) - len(row))
                tds = "".join(
                    f"<td>{render_inline(c, route_map)}</td>" for c in padded[: len(headers)]
                )
                body_rows.append(f"<tr>{tds}</tr>")
            out.append(
                '<div class="table-wrap"><table>'
                f"<thead><tr>{th_html}</tr></thead>"
                f"<tbody>{''.join(body_rows)}</tbody>"
                "</table></div>"
            )
            continue

        # Unordered list
        if re.match(r"^[-*]\s+", stripped):
            items: list[str] = []
            while i < n:
                cur = lines[i].strip()
                m_item = re.match(r"^[-*]\s+(.+)$", cur)
                if m_item:
                    items.append(m_item.group(1))
                    i += 1
                elif cur and lines[i].startswith(("  ", "\t")) and items:
                    items[-1] += " " + cur
                    i += 1
                else:
                    break
            lis = "".join(f"<li>{render_inline(it, route_map)}</li>" for it in items)
            out.append(f"<ul>{lis}</ul>")
            continue

        # Ordered list
        if re.match(r"^\d+\.\s+", stripped):
            items = []
            while i < n:
                cur = lines[i].strip()
                m_item = re.match(r"^\d+\.\s+(.+)$", cur)
                if m_item:
                    items.append(m_item.group(1))
                    i += 1
                elif cur and lines[i].startswith(("  ", "\t")) and items:
                    items[-1] += " " + cur
                    i += 1
                else:
                    break
            lis = "".join(f"<li>{render_inline(it, route_map)}</li>" for it in items)
            out.append(f"<ol>{lis}</ol>")
            continue

        # Paragraph
        para_lines: list[str] = []
        while i < n:
            cur = lines[i].strip()
            if (
                not cur
                or cur.startswith(("#", ">", "```"))
                or re.match(r"^(?:---+|\*\*\*+|___+)\s*$", cur)
                or re.match(r"^[-*]\s+", cur)
                or re.match(r"^\d+\.\s+", cur)
                or re.match(r"^!\[[^\]]*\]\([^)\s]+\)\s*$", cur)
                or ("|" in cur and i + 1 < n and _is_table_sep(lines[i + 1]))
            ):
                break
            para_lines.append(cur)
            i += 1
        para_text = " ".join(para_lines)
        out.append(f"<p>{render_inline(para_text, route_map)}</p>")

    return "\n".join(out), toc


def render_markdown(md_text: str, route_map: dict[str, str], *, skip_first_h1: bool = False) -> str:
    """Render Markdown to HTML (backward-compatible wrapper)."""
    rendered, _ = render_markdown_with_toc(
        md_text, route_map, skip_first_h1=skip_first_h1
    )
    return rendered


def _extract_byline_author(md_text: str) -> str:
    for ln in md_text.splitlines()[:10]:
        s = ln.strip()
        m = re.match(r"^\*By\s+(.+?)\*$", s)
        if m:
            first_part = m.group(1).split("·")[0].strip()
            if first_part:
                return first_part
    return "Sara · Den Lead"


def _estimate_reading_time(word_count: int) -> str:
    mins = max(2, round(word_count / 220))
    return f"{mins} min read"


def _extract_searchable_body(md_text: str, max_chars: int = 1800) -> str:
    """Produce a sanitized plain-text snippet for client-side instant search."""
    cleaned = sanitize_github_references(md_text).replace("\r\n", "\n")
    cleaned = re.sub(r"```[a-zA-Z0-9_+-]*\n[\s\S]*?\n```", " ", cleaned)
    cleaned = re.sub(r"!\[([^\]]*)\]\([^)]+\)", " ", cleaned)
    cleaned = re.sub(r"^#{1,6}\s+", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"^[|:\-\s]+$", " ", cleaned, flags=re.MULTILINE)
    plain = strip_markdown_inline(cleaned)
    plain = re.sub(r"\s+", " ", plain).strip()
    return plain[:max_chars]


def _extract_first_paragraph(md_text: str) -> str:
    """Extract the first substantive plain-text paragraph from a markdown document."""
    for block in re.split(r"\n\s*\n", md_text.replace("\r\n", "\n")):
        s = block.strip()
        if not s:
            continue
        if s.startswith(("#", "![", "---", "```", "|", ">")):
            continue
        if re.match(r"^\*By\s+", s) or re.match(r"^\*Hi\s+[—-]", s):
            continue
        plain = strip_markdown_inline(s)
        if len(plain) >= 35:
            return plain[:220].rstrip(" ,;:") + ("…" if len(plain) > 220 else "")
    return ""


def _discover_wiki_catalog(
    wiki_dir: pathlib.Path,
) -> tuple[list[BlogPost], list[DocPage], dict[str, str]]:
    """Catalog all Engineering Blog posts and Wiki Architecture Docs from `docs/wiki/`."""
    all_md_files = {
        normalize_wiki_key(p.stem): p
        for p in sorted(wiki_dir.glob("*.md"))
        if not p.name.startswith("_") and p.name != "Blog.md"
    }

    posts: list[BlogPost] = []
    seen_keys: set[str] = set()

    # 1. Parse Blog.md for canonical blog metadata, ordering, categories, and summaries
    blog_index_path = wiki_dir / "Blog.md"
    if blog_index_path.is_file():
        blog_md = blog_index_path.read_text(encoding="utf-8")
        current_section = "Engineering Stories"
        lines = blog_md.splitlines()
        idx = 0
        while idx < len(lines):
            line = lines[idx].strip()
            sec_m = re.match(r"^##\s+(.+)$", line)
            if sec_m:
                current_section = strip_markdown_inline(sec_m.group(1))
                idx += 1
                continue

            post_m = re.match(r"^###\s+(\d+)\s+·\s+\[([^\]]+)\]\(([^)]+)\)\s*$", line)
            if post_m:
                num = post_m.group(1).zfill(2)
                title = strip_markdown_inline(post_m.group(2))
                target = post_m.group(3).strip()
                key = normalize_wiki_key(target)
                source_path = all_md_files.get(key)
                if source_path is None:
                    raise FileNotFoundError(
                        f"Blog.md references missing wiki post: {target!r}"
                    )

                category = "Engineering"
                reading_time = "5 min read"
                summary = ""

                idx += 1
                if idx < len(lines) and lines[idx].strip().startswith("*"):
                    meta_line = lines[idx].strip().strip("*")
                    parts = [p.strip() for p in meta_line.split("·")]
                    if len(parts) >= 2:
                        category = parts[0]
                        reading_time = parts[1]
                    elif parts:
                        category = parts[0]
                    idx += 1

                while idx < len(lines) and not lines[idx].strip():
                    idx += 1
                summary_lines: list[str] = []
                while (
                    idx < len(lines)
                    and lines[idx].strip()
                    and not lines[idx].strip().startswith(("#", "---"))
                ):
                    summary_lines.append(lines[idx].strip())
                    idx += 1
                summary = strip_markdown_inline(" ".join(summary_lines))

                raw = source_path.read_text(encoding="utf-8")
                imgs = [resolve_asset_url(m) for m in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", raw)]
                hero_img = next((u for u in imgs if u.endswith("-hero.jpg")), imgs[0] if imgs else "")
                diag_img = next((u for u in imgs if u.endswith(".svg")), "")
                slug = slugify(source_path.stem)
                words = len(strip_markdown_inline(raw).split())
                pub_date = _STORY_PUBLISH_DATES.get(num, _DEFAULT_DOC_UPDATED_DATE)

                posts.append(
                    BlogPost(
                        number=num,
                        slug=slug,
                        route=f"/blog/{slug}",
                        title=title,
                        section=current_section,
                        category=category,
                        reading_time=reading_time,
                        summary=summary or _extract_first_paragraph(raw),
                        hero_image=hero_img,
                        diagram_image=diag_img,
                        source_file=source_path.name,
                        word_count=words,
                        published_date=pub_date,
                        published_label=_format_iso_date_label(pub_date),
                        author=_extract_byline_author(raw),
                    )
                )
                seen_keys.add(key)
                continue
            idx += 1

    # 2. Parse _Sidebar.md for canonical docs ordering and group labels
    docs: list[DocPage] = []
    sidebar_path = wiki_dir / "_Sidebar.md"
    doc_order = 0
    if sidebar_path.is_file():
        current_group = "Documentation"
        in_blog_section = False
        for raw_line in sidebar_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            grp_m = re.match(r"^\*\*([^*]+)\*\*$", line)
            if grp_m:
                current_group = grp_m.group(1).strip()
                in_blog_section = current_group.lower() == "engineering blog"
                continue
            if in_blog_section:
                continue
            link_m = re.match(r"^-\s+\[([^\]]+)\]\(([^)]+)\)\s*$", line)
            if link_m:
                title = strip_markdown_inline(link_m.group(1))
                target = link_m.group(2).strip()
                key = normalize_wiki_key(target)
                if key in seen_keys or key == "blog":
                    continue
                source_path = all_md_files.get(key)
                if source_path is None:
                    raise FileNotFoundError(
                        f"_Sidebar.md references missing wiki doc: {target!r}"
                    )
                raw = source_path.read_text(encoding="utf-8")
                imgs = [resolve_asset_url(m) for m in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", raw)]
                diag_img = next((u for u in imgs if u.endswith(".svg")), imgs[0] if imgs else "")
                doc_order += 1
                slug = slugify(source_path.stem)
                doc_words = len(strip_markdown_inline(raw).split())
                docs.append(
                    DocPage(
                        order=doc_order,
                        slug=slug,
                        route=f"/docs/{slug}",
                        title=title,
                        group=current_group,
                        summary=_extract_first_paragraph(raw),
                        diagram_image=diag_img,
                        source_file=source_path.name,
                        word_count=doc_words,
                        reading_time=_estimate_reading_time(doc_words),
                        updated_date=_DEFAULT_DOC_UPDATED_DATE,
                    )
                )
                seen_keys.add(key)

    # Include any remaining uncataloged markdown files as docs so nothing is ever lost
    for key, source_path in sorted(all_md_files.items()):
        if key in seen_keys:
            continue
        raw = source_path.read_text(encoding="utf-8")
        h1_m = re.search(r"^#\s+(.+)$", raw, re.MULTILINE)
        title = strip_markdown_inline(h1_m.group(1)) if h1_m else source_path.stem.replace("-", " ")
        imgs = [resolve_asset_url(m) for m in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", raw)]
        diag_img = next((u for u in imgs if u.endswith(".svg")), imgs[0] if imgs else "")
        doc_order += 1
        slug = slugify(source_path.stem)
        doc_words = len(strip_markdown_inline(raw).split())
        docs.append(
            DocPage(
                order=doc_order,
                slug=slug,
                route=f"/docs/{slug}",
                title=title,
                group="Reference",
                summary=_extract_first_paragraph(raw),
                diagram_image=diag_img,
                source_file=source_path.name,
                word_count=doc_words,
                reading_time=_estimate_reading_time(doc_words),
                updated_date=_DEFAULT_DOC_UPDATED_DATE,
            )
        )
        seen_keys.add(key)

    # Build internal wiki-target -> web-route map
    route_map: dict[str, str] = {"blog": "/blog"}
    for post in posts:
        route_map[normalize_wiki_key(pathlib.Path(post.source_file).stem)] = post.route
        route_map[post.slug] = post.route
    for doc in docs:
        route_map[normalize_wiki_key(pathlib.Path(doc.source_file).stem)] = doc.route
        route_map[doc.slug] = doc.route

    return posts, docs, route_map


def _load_concepts_diagrams_module(concepts_dir: pathlib.Path) -> Any:
    """Dynamically load `site/concepts/diagrams.py` relative to `concepts_dir`."""
    diagrams_path = concepts_dir / "diagrams.py"
    if not diagrams_path.is_file():
        raise FileNotFoundError(f"Concepts diagrams module not found: {diagrams_path}")
    mod_name = "wolfepack_site_concepts_diagrams"
    spec = importlib.util.spec_from_file_location(mod_name, diagrams_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load concepts diagrams module: {diagrams_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _discover_concepts_catalog(
    concepts_dir: pathlib.Path,
) -> tuple[list[ConceptGroup], list[ConceptPage]]:
    """Load the canonical 5-group, 20-concept catalog from `site/concepts/`."""
    catalog_path = concepts_dir / "catalog.json"
    if not catalog_path.is_file():
        raise FileNotFoundError(f"Concepts catalog not found: {catalog_path}")
    raw_catalog = json.loads(catalog_path.read_text(encoding="utf-8"))

    groups = [
        ConceptGroup(
            key=str(g["key"]),
            title=str(g["title"]),
            kicker=str(g.get("kicker", "Concepts")),
            description=str(g.get("description", "")),
        )
        for g in raw_catalog.get("groups", [])
    ]

    concepts: list[ConceptPage] = []
    pages_dir = concepts_dir / "pages"
    for item in raw_catalog.get("concepts", []):
        slug = str(item["slug"])
        md_file = pages_dir / f"{slug}.md"
        if not md_file.is_file():
            raise FileNotFoundError(f"Concept markdown source missing: {md_file}")
        md_raw = md_file.read_text(encoding="utf-8")
        word_count = len(strip_markdown_inline(md_raw).split())
        concepts.append(
            ConceptPage(
                order=int(item["order"]),
                slug=slug,
                route=f"/docs/concepts/{slug}",
                title=str(item["title"]),
                group_key=str(item["group_key"]),
                group=str(item["group"]),
                summary=str(item["summary"]),
                visual_kind=str(item["visual_kind"]),
                visual_id=str(item["visual_id"]),
                visual_focus=str(item.get("visual_focus", "")),
                visual_label=str(item.get("visual_label", "")),
                source_file=f"pages/{slug}.md",
                glance=list(item.get("glance", [])),
                related_concepts=list(item.get("related_concepts", [])),
                related_reading=list(item.get("related_reading", [])),
                word_count=word_count,
                reading_time=_estimate_reading_time(word_count),
                updated_date=_DEFAULT_DOC_UPDATED_DATE,
            )
        )
    concepts.sort(key=lambda c: c.order)
    return groups, concepts


# wp-643.26: content-hash cache busting for `/static` CSS/JS assets. `site/server.py`
# serves them with `Cache-Control: public, max-age=86400`, so every rendered page
# appends `?v=<sha256 prefix>` computed from the asset bytes at build time: browsers
# and CDNs pick up updates immediately while unchanged assets stay cached.
# `build_site()` populates the module-level cache from the static dir before any
# page renders; `_static_asset_url()` degrades to the bare path when unknown.
_STATIC_ASSET_HASH_LEN = 12
_STATIC_ASSET_HASHES: dict[str, str] = {}


def _compute_static_asset_hashes(static_dir: pathlib.Path) -> dict[str, str]:
    """Map each static asset filename (CSS, JS, images) to a short SHA-256 content hash."""
    hashes: dict[str, str] = {}
    if static_dir.is_dir():
        for asset_file in sorted(static_dir.iterdir()):
            if asset_file.is_file() and asset_file.suffix.lower() in (
                ".css",
                ".js",
                ".jpg",
                ".jpeg",
                ".png",
                ".webp",
            ):
                digest = hashlib.sha256(asset_file.read_bytes()).hexdigest()
                hashes[asset_file.name] = digest[:_STATIC_ASSET_HASH_LEN]
    return hashes


def _static_asset_url(name: str) -> str:
    """`/static/<name>` with a `?v=<content hash>` suffix when the hash is known."""
    base = f"/static/{name}"
    digest = _STATIC_ASSET_HASHES.get(name)
    return f"{base}?v={digest}" if digest else base


def _theme_boot_script() -> str:
    return f'<script src="{_static_asset_url("theme-init.js")}"></script>'


def _render_shell(
    *,
    title: str,
    description: str,
    body_html: str,
    active_nav: str = "home",
    og_image: str = "/assets/blog-index-hero.jpg",
    canonical_path: str = "/",
    base_url: str = DEFAULT_SITE_BASE_URL,
    og_type: str = "website",
    published_date: str = "",
    article_section: str = "",
    include_canonical: bool = True,
    robots_meta: str = "",
    body_class: str = "",
    head_scripts: tuple[str, ...] = (),
    header_extra_html: str = "",
    after_main_html: str = "",
    extra_scripts: tuple[str, ...] = (),
) -> str:
    # wp-643.26: top-nav labels stay short so the desktop header sits on ONE crisp
    # single line down to the 1180px hamburger breakpoint. The full "Engineering
    # Blog" label lives on in the footer nav, breadcrumbs and page titles.
    nav_items = [
        ("home", "Home", "/"),
        ("download", "Download", "/download"),
        ("benchmarks", "Benchmarks", "/#benchmarks"),
        ("architecture", "Agent OS", "/#architecture"),
        ("blog", "Blog", "/blog"),
        ("docs", "Docs", "/docs"),
        ("concepts", "Concepts", "/docs/concepts"),
        ("founder", "Founder", "/founder"),
    ]
    nav_links_html = "".join(
        f'<li><a href="{href}"'
        f'{" aria-current=\"page\"" if key == active_nav else ""}>'
        f"{html.escape(label)}</a></li>"
        for key, label, href in nav_items
    )

    escaped_title = html.escape(title)
    escaped_desc = html.escape(description, quote=True)
    canonical_url = html.escape(absolute_url(base_url, canonical_path), quote=True)
    og_image_url = html.escape(absolute_url(base_url, og_image), quote=True)
    rss_url = html.escape(absolute_url(base_url, "/blog/feed.xml"), quote=True)
    escaped_og_type = html.escape(og_type, quote=True)

    head_extra_lines: list[str] = []
    if robots_meta:
        head_extra_lines.append(
            f'  <meta name="robots" content="{html.escape(robots_meta, quote=True)}">'
        )
    if include_canonical:
        head_extra_lines.append(f'  <link rel="canonical" href="{canonical_url}">')
    head_extra_html = ("\n" + "\n".join(head_extra_lines)) if head_extra_lines else ""

    article_meta_lines: list[str] = []
    if og_type == "article" and published_date:
        article_meta_lines.append(
            f'  <meta property="article:published_time" content="{html.escape(published_date, quote=True)}T16:00:00Z">'
        )
    if og_type == "article" and article_section:
        article_meta_lines.append(
            f'  <meta property="article:section" content="{html.escape(article_section, quote=True)}">'
        )
    article_meta_html = ("\n" + "\n".join(article_meta_lines)) if article_meta_lines else ""

    head_scripts_html = "".join(
        f'\n  <script src="{html.escape(src, quote=True)}"></script>'
        for src in head_scripts
    )
    extra_scripts_html = "".join(
        f'\n  <script src="{html.escape(src, quote=True)}" defer></script>'
        for src in extra_scripts
    )
    body_class_attr = f' class="{html.escape(body_class, quote=True)}"' if body_class else ""
    header_extra_block = f"\n        {header_extra_html}" if header_extra_html else ""
    after_main_block = f"\n  {after_main_html}" if after_main_html else ""

    # wp-643.26: cache-busted static asset URLs (?v=<sha256 content prefix>).
    styles_href = _static_asset_url("styles.css")
    app_src = _static_asset_url("app.js")

    return f"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{escaped_title}</title>
  <meta name="description" content="{escaped_desc}">{head_extra_html}
  <link rel="alternate" type="application/rss+xml" title="WolfePack Engineering Blog" href="{rss_url}">
  <meta property="og:type" content="{escaped_og_type}">
  <meta property="og:site_name" content="WolfePack">
  <meta property="og:title" content="{escaped_title}">
  <meta property="og:description" content="{escaped_desc}">
  <meta property="og:image" content="{og_image_url}">
  <meta property="og:url" content="{canonical_url}">{article_meta_html}
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="{escaped_title}">
  <meta name="twitter:description" content="{escaped_desc}">
  <meta name="twitter:image" content="{og_image_url}">
  <meta name="theme-color" content="#0b0a09">
  <link rel="icon" type="image/svg+xml" href="/favicon.svg?v=2">
  <link rel="icon" href="/favicon.ico?v=2" sizes="any">
  <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">
  {_theme_boot_script()}{head_scripts_html}
  <link rel="stylesheet" href="{styles_href}">
</head>
<body{body_class_attr}>
  <a class="skip-link" href="#main-content">Skip to content</a>
  <header class="site-header">
    <div class="container header-inner">
      <a class="brand" href="/">
        <span class="brand-mark" aria-hidden="true"><img class="brand-mark-img" src="/favicon.svg" alt="" width="34" height="34" decoding="async"></span>
        <span class="brand-text">
          <span class="brand-name">WolfePack</span>
          <span class="brand-tag">Sovereign Agent OS · Early Access</span>
        </span>
      </a>
      <nav id="primary-nav" class="site-nav" aria-label="Primary navigation">
        <ul class="nav-links">
          {nav_links_html}
        </ul>
      </nav>
      <div class="header-actions">{header_extra_block}
        <a class="github-link" href="https://github.com/dion-hagan/wolfepack" target="_blank" rel="noopener noreferrer" aria-label="WolfePack on GitHub">
          <svg class="github-icon" viewBox="0 0 16 16" width="15" height="15" fill="currentColor" aria-hidden="true">
            <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8z"/>
          </svg>
          <span class="github-link-label">GitHub</span>
        </a>
        <button type="button" class="theme-toggle" data-theme-toggle aria-pressed="false" aria-label="Switch to light theme">
          <span data-theme-icon aria-hidden="true">&#9728;</span>
          <span data-theme-label>Light</span>
        </button>
        <a class="btn btn-primary btn-sm header-cta" href="/#early-access">Join the Pack &rarr;</a>
        <button type="button" class="nav-toggle" data-nav-toggle aria-controls="primary-nav" aria-expanded="false" aria-label="Toggle navigation menu">
          &#9776;
        </button>
      </div>
    </div>
  </header>

  <main id="main-content">
    {body_html}
  </main>

  <footer class="site-footer">
    <div class="container footer-inner">
      <div class="footer-copy">
        WolfePack &amp; WolfeDen &middot; Sovereign Agent OS &middot; Private Early Access
      </div>
      <nav class="footer-links" aria-label="Footer navigation">
        <a href="/">Home</a>
        <a href="/download">Download</a>
        <a href="/#benchmarks">Benchmarks</a>
        <a href="/#architecture">Agent OS</a>
        <a href="/blog">Blog</a>
        <a href="/docs">Docs</a>
        <a href="/docs/concepts">Concepts</a>
        <a href="/founder">Founder</a>
        <a href="https://github.com/dion-hagan/wolfepack" target="_blank" rel="noopener noreferrer">GitHub</a>
        <a href="https://github.com/dion-hagan/wolfepack/releases" target="_blank" rel="noopener noreferrer">Releases</a>
        <a href="/blog/feed.xml">RSS Feed</a>
        <a href="/sitemap.xml">Sitemap</a>
        <a href="/#early-access">Early Access</a>
      </nav>
    </div>
  </footer>
  <div id="termTooltip" class="term-popover" role="tooltip" aria-hidden="true"></div>{after_main_block}
  <script src="{app_src}" defer></script>{extra_scripts_html}
</body>
</html>
"""


def _render_toc_panel(toc_items: list[dict[str, Any]], *, label: str = "On This Page") -> str:
    if not toc_items:
        return ""
    lis = "\n".join(
        f'<li class="{"toc-sub" if item["level"] >= 3 else "toc-top"}">'
        f'<a href="#{html.escape(item["id"], quote=True)}">{html.escape(item["text"])}</a></li>'
        for item in toc_items
    )
    return (
        '<aside class="toc-aside" aria-label="Table of contents">'
        '<details class="toc-details" data-toc open>'
        f'<summary class="toc-summary"><span>{html.escape(label)}</span>'
        '<span class="toc-chevron" aria-hidden="true">&#9662;</span></summary>'
        '<nav class="toc-nav" aria-label="Section headings">'
        f'<ul class="toc-list">{lis}</ul>'
        "</nav></details></aside>"
    )


def _render_search_widget(
    *,
    scope: str,
    placeholder: str,
    filter_groups: list[tuple[str, str, int]],
) -> str:
    pills_html = "\n".join(
        f'<button type="button" class="filter-pill{" is-active" if idx == 0 else ""}" '
        f'data-filter-pill="{html.escape(key, quote=True)}" '
        f'aria-pressed="{"true" if idx == 0 else "false"}">'
        f'{html.escape(label)} <span class="filter-count">{count}</span></button>'
        for idx, (key, label, count) in enumerate(filter_groups)
    )
    return f"""
    <div class="search-widget" data-search-widget data-search-scope="{html.escape(scope, quote=True)}">
      <div class="search-bar">
        <div class="search-input-wrap">
          <span class="search-icon" aria-hidden="true">&#128269;</span>
          <input
            id="site-search-input"
            type="search"
            class="search-input"
            data-site-search
            placeholder="{html.escape(placeholder, quote=True)}"
            aria-label="Search blog posts and documentation"
            autocomplete="off"
          >
          <button type="button" class="search-clear is-hidden" data-search-clear aria-label="Clear search">Clear</button>
        </div>
        <div class="search-scope-row" role="group" aria-label="Filter sections">
          {pills_html}
        </div>
      </div>
      <div class="search-status" data-search-status role="status" aria-live="polite"></div>
      <div class="search-results-panel is-hidden" data-search-results aria-label="Search results"></div>
    </div>
    """


# Canonical Post 10 identity for the landing hero card, used when a catalog render
# (e.g. hermetic test renders) has no Post 10 to resolve dynamically.
_DEFAULT_HERO_POST_TITLE = (
    "Leading the Pack: Why Multi-Agent AI Needs a Command Post, Not Another Chat Box"
)
_DEFAULT_HERO_POST_ROUTE = (
    "/blog/leading-the-pack-why-multi-agent-ai-needs-a-command-post-not-another-chat-box"
)


def _normalize_iso_utc(raw: str | None) -> str:
    """Parse an ISO-8601 timestamp (including offsets) and format as UTC `YYYY-MM-DDTHH:MM:SSZ`."""
    if not raw or not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_utc_dt(raw: str | None) -> datetime | None:
    norm = _normalize_iso_utc(raw)
    if not norm:
        return None
    return datetime.fromisoformat(norm[:-1] + "+00:00")


def _compute_commits_per_day(count: int, since_iso: str, last_ship_at: str = "") -> float:
    since_dt = _parse_iso_utc_dt(since_iso) or _parse_iso_utc_dt(DEFAULT_TICKER_SINCE_ISO)
    now_dt = datetime.now(timezone.utc)
    ship_dt = _parse_iso_utc_dt(last_ship_at)
    ref_dt = ship_dt if (ship_dt is not None and ship_dt > now_dt) else now_dt
    assert since_dt is not None
    elapsed_days = max(1.0, (ref_dt - since_dt).total_seconds() / 86400.0)
    return round(max(0, int(count)) / elapsed_days, 1)


def _format_utc_ship_fallback(iso_utc: str) -> str:
    dt = _parse_iso_utc_dt(iso_utc)
    if dt is None:
        return "recently"
    return f"{dt.strftime('%b')} {dt.day}, {dt.strftime('%H:%M')} UTC"


def _newer_iso_utc(a: str, b: str) -> str:
    dt_a = _parse_iso_utc_dt(a)
    dt_b = _parse_iso_utc_dt(b)
    if dt_a and dt_b:
        return dt_a.strftime("%Y-%m-%dT%H:%M:%SZ") if dt_a >= dt_b else dt_b.strftime("%Y-%m-%dT%H:%M:%SZ")
    if dt_a:
        return dt_a.strftime("%Y-%m-%dT%H:%M:%SZ")
    if dt_b:
        return dt_b.strftime("%Y-%m-%dT%H:%M:%SZ")
    return ""


def _compute_ticker_seed(
    *,
    baseline_path: pathlib.Path | None = DEFAULT_TICKER_BASELINE_PATH,
    base_count_override: int | None = None,
) -> dict[str, Any]:
    """Compute monotonic commit ticker seed from git metadata, checked-in baseline, and env override."""
    baseline_count = 0
    since_iso = DEFAULT_TICKER_SINCE_ISO
    baseline_last_ship = ""

    if baseline_path is not None and pathlib.Path(baseline_path).is_file():
        try:
            raw_data = json.loads(pathlib.Path(baseline_path).read_text(encoding="utf-8"))
            if isinstance(raw_data, dict):
                baseline_count = max(0, int(raw_data.get("count", 0)))
                cand_since = _normalize_iso_utc(raw_data.get("since_iso"))
                if cand_since:
                    since_iso = cand_since
                baseline_last_ship = _normalize_iso_utc(raw_data.get("last_ship_at"))
        except (OSError, ValueError, TypeError):
            pass

    git_count = 0
    git_last_ship = ""
    try:
        cnt_proc = subprocess.run(
            ["git", "rev-list", "--count", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if cnt_proc.returncode == 0 and cnt_proc.stdout.strip().isdigit():
            git_count = int(cnt_proc.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        pass

    try:
        ts_proc = subprocess.run(
            ["git", "log", "-1", "--format=%cI", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if ts_proc.returncode == 0:
            git_last_ship = _normalize_iso_utc(ts_proc.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass

    override_count = 0
    if base_count_override is not None:
        override_count = max(0, int(base_count_override))
    else:
        env_raw = os.environ.get("TICKER_BASE_COUNT", "").strip()
        if env_raw:
            try:
                override_count = max(0, int(env_raw))
            except ValueError:
                pass

    count = max(git_count, baseline_count, override_count)
    last_ship_at = _newer_iso_utc(git_last_ship, baseline_last_ship) or since_iso
    return {
        "count": count,
        "since_iso": since_iso,
        "last_ship_at": last_ship_at,
    }


def _render_commit_ticker(ticker_seed: dict[str, Any]) -> str:
    count = max(0, int(ticker_seed.get("count", 0)))
    since_iso = _normalize_iso_utc(ticker_seed.get("since_iso")) or DEFAULT_TICKER_SINCE_ISO
    last_ship_at = _normalize_iso_utc(ticker_seed.get("last_ship_at")) or since_iso
    commits_per_day = _compute_commits_per_day(count, since_iso, last_ship_at)
    digits_html = "".join(
        f'<span class="ticker-digit" data-digit="{html.escape(ch, quote=True)}">{html.escape(ch)}</span>'
        for ch in str(count)
    )
    fallback_ship = _format_utc_ship_fallback(last_ship_at)
    return (
        f'<div class="commit-ticker" id="commit-ticker" '
        f'role="region" aria-label="Live repository commit velocity" '
        f'data-ticker-count="{count}" '
        f'data-ticker-since="{html.escape(since_iso, quote=True)}" '
        f'data-ticker-last-ship="{html.escape(last_ship_at, quote=True)}" '
        f'data-ticker-cadence="{commits_per_day:.1f}">'
        f'<span class="ticker-flare" aria-hidden="true"></span>'
        f'<div class="ticker-primary">'
        f'<span class="ticker-live" title="Streaming main branch pushes">'
        f'<span class="ticker-dot" aria-hidden="true"></span>'
        f'<span>LIVE &middot; MAIN</span>'
        f'</span>'
        f'<span class="ticker-count-group">'
        f'<span class="ticker-odometer" data-ticker-odometer aria-live="polite" aria-atomic="true">{digits_html}</span>'
        f'<span class="ticker-unit">commits</span>'
        f'</span>'
        f'<span class="ticker-delta-badge" data-ticker-delta aria-live="polite" hidden></span>'
        f'</div>'
        f'<div class="ticker-metrics">'
        f'<span class="ticker-metric"><span class="ticker-metric-key">vel</span> '
        f'<span class="ticker-cadence" data-ticker-cadence>~{commits_per_day:.1f}/day</span></span>'
        f'<span class="ticker-sep" aria-hidden="true">|</span>'
        f'<span class="ticker-metric"><span class="ticker-metric-key">ship</span> '
        f'<time class="ticker-last-ship" data-ticker-last-ship-el datetime="{html.escape(last_ship_at, quote=True)}">'
        f'{html.escape(fallback_ship)}</time></span>'
        f'</div>'
        f'</div>'
    )


def _render_product_shot_figure(
    *,
    stem: str,
    figure_label: str,
    title: str,
    caption: str,
    alt_dark: str,
    alt_light: str,
    width: int,
    height: int,
    extra_class: str = "",
) -> str:
    """Render a theme-aware Dark/Light WolfeDen screenshot figure with pure CSS switching."""
    dark_url = html.escape(_static_asset_url(f"wolfeden-{stem}-dark.jpg"), quote=True)
    light_url = html.escape(_static_asset_url(f"wolfeden-{stem}-light.jpg"), quote=True)
    fig_cls = f"product-shot-figure {extra_class}".strip()
    return f"""<figure class="{html.escape(fig_cls, quote=True)}">
          <div class="product-shot-frame">
            <img class="shot-img shot-img-dark" src="{dark_url}" alt="{html.escape(alt_dark, quote=True)}" width="{width}" height="{height}" loading="lazy" decoding="async">
            <img class="shot-img shot-img-light" src="{light_url}" alt="{html.escape(alt_light, quote=True)}" width="{width}" height="{height}" loading="lazy" decoding="async">
          </div>
          <figcaption class="product-shot-caption">
            <span class="product-shot-label">{html.escape(figure_label)}</span>
            <span class="product-shot-title">{html.escape(title)}</span>
            <span class="product-shot-desc">{html.escape(caption)}</span>
          </figcaption>
        </figure>"""


def _term_button(label: str, *, term: str, definition: str, href: str = "") -> str:
    """Render an accessible dotted-amber inline term trigger with plain-English tooltip data."""
    href_attr = f' data-href="{html.escape(href, quote=True)}"' if href else ""
    return (
        f'<button type="button" class="term"'
        f' data-term="{html.escape(term, quote=True)}"'
        f' data-def="{html.escape(definition, quote=True)}"'
        f"{href_attr}>{html.escape(label)}</button>"
    )


def _load_site_copy(content_dir: pathlib.Path) -> dict[str, dict[str, dict[str, str]]]:
    """Load the editable Founder Mode copy files `<content_dir>/<page>.json` (wp-643.39).

    Each file maps a flat dotted key to `{"mode": "text"|"inline", "value": "..."}`:
      - `text` values are plain copy. `<`/`>` are escaped on render; HTML entities
        (`&middot;`, `&mdash;`, `&rsquo;`, `&amp;`, ...) are stored verbatim and pass
        through untouched so the rendered page matches the pre-extraction markup.
      - `inline` values may carry safe inline markup (`<strong>`, `<em>`, `<code>`,
        `<br>`, `<a href>`, nested spans) and `{{term:Label}}` tokens that resolve to
        the page's tooltip buttons; they are inserted verbatim.
    """
    content_dir = pathlib.Path(content_dir)
    site_copy: dict[str, dict[str, dict[str, str]]] = {}
    for page in COPY_PAGES:
        path = content_dir / f"{page}.json"
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
        if not isinstance(raw, dict):
            raise ValueError(f"Copy file {path} must contain a JSON object of key entries")
        entries: dict[str, dict[str, str]] = {}
        for key, entry in raw.items():
            if not isinstance(entry, dict) or set(entry) != {"mode", "value"}:
                raise ValueError(
                    f"Copy key {key!r} in {path} must be an object with exactly 'mode' and 'value'"
                )
            mode = entry["mode"]
            value = entry["value"]
            if mode not in ("text", "inline"):
                raise ValueError(
                    f"Copy key {key!r} in {path} has invalid mode {mode!r} (expected 'text' or 'inline')"
                )
            if not isinstance(value, str):
                raise ValueError(f"Copy key {key!r} in {path} value must be a string")
            entries[key] = {"mode": mode, "value": value}
        site_copy[page] = entries
    return site_copy


def _escape_copy_text(value: str) -> str:
    """Escape a text-mode copy value for HTML insertion (wp-643.39).

    Only `<` and `>` are escaped. Values intentionally carry HTML entities
    (`&middot;`, `&mdash;`, `&rsquo;`, `&amp;`, `&ldquo;`, ...) verbatim so the
    rendered page matches the pre-extraction markup; escaping `&` would
    double-escape every entity. Injected `<script>`-style tags are still
    neutralized because their angle brackets become inert text.
    """
    return value.replace("<", "&lt;").replace(">", "&gt;")


_TERM_TOKEN_RE = re.compile(r"\{\{term:([^{}]+)\}\}")


def _substitute_copy_terms(value: str, term_map: dict[str, str]) -> str:
    """Resolve `{{term:Label}}` tokens in an inline copy value to tooltip buttons."""

    def _replace(match: re.Match[str]) -> str:
        label = match.group(1)
        if label not in term_map:
            raise KeyError(
                f"Inline copy references unknown term token {{{{{label}}}}} "
                f"(known labels: {', '.join(sorted(term_map))})"
            )
        return term_map[label]

    return _TERM_TOKEN_RE.sub(_replace, value)


def _copy_attr(manifest: dict[str, Any], page: str, key: str, mode: str) -> str:
    """Return the Founder Mode stamp attributes for `<page>.<key>` and record them.

    wp-643.39 (Founder Mode Phase 1): every stamped element carries
    `data-copy-key` / `data-copy-mode`, and `manifest` records the full key map
    emitted as `copy-manifest.json`, which Phase 2 server-side copy editing
    validates against.
    """
    full_key = f"{page}.{key}"
    manifest[full_key] = {
        "file": f"site/content/{page}.json",
        "page": page,
        "key": key,
        "mode": mode,
    }
    return f' data-copy-key="{full_key}" data-copy-mode="{mode}"'


def _page_copy_stamper(
    page: str,
    copy: dict[str, dict[str, str]],
    manifest: dict[str, Any],
    term_map: dict[str, str],
) -> Callable[..., str]:
    """Return a `stamped(tag, key, *, attrs="") -> str` renderer for one page (wp-643.39).

    The helper looks the key up in `copy`, renders its value (escaping text-mode
    values, substituting `{{term:...}}` tokens in inline values), records the
    manifest entry via `_copy_attr`, and wraps the result in the element tag with
    any caller-provided attributes preserved ahead of the copy attributes.
    """

    def stamped(tag: str, key: str, *, attrs: str = "") -> str:
        entry = copy[key]
        mode = entry["mode"]
        value = entry["value"]
        if mode == "inline":
            rendered = _substitute_copy_terms(value, term_map)
        else:
            rendered = _escape_copy_text(value)
        attr_prefix = f" {attrs}" if attrs else ""
        return f"<{tag}{attr_prefix}{_copy_attr(manifest, page, key, mode)}>{rendered}</{tag}>"

    return stamped


def _render_home_mode_switcher() -> str:
    """Segmented `1 · Human` / `0 · Nerd` header pill for `/`."""
    return (
        '<div class="hm-switcher" id="home-mode-switcher" role="group" '
        'aria-label="Switch between Human and Nerd homepage">'
        '<button type="button" class="hm-switcher-btn" data-home-mode-btn="human" '
        'aria-pressed="false" aria-label="Switch to Human homepage">'
        "1 &middot; Human"
        "</button>"
        '<button type="button" class="hm-switcher-btn" data-home-mode-btn="nerd" '
        'aria-pressed="false" aria-label="Switch to Nerd homepage">'
        "0 &middot; Nerd"
        "</button>"
        "</div>"
    )


def _render_home_mode_doorway() -> str:
    """First-visit `1` vs `0` homepage doorway modal (zero inline styles/scripts)."""
    return """<div class="hm-doorway" id="home-mode-doorway" role="dialog" aria-modal="true" aria-labelledby="home-doorway-title" aria-hidden="true" hidden>
    <div class="hm-doorway-card">
      <p class="hm-doorway-kicker">Quick vibe check &middot; 1 tap</p>
      <h2 class="hm-doorway-title" id="home-doorway-title">What number comes first when you count?</h2>
      <p class="hm-doorway-sub">No wrong answers &mdash; we just want to hand you the version written in your actual language.</p>
      <div class="hm-doorway-grid">
        <button type="button" class="hm-pick-tile" data-pick-mode="human">
          <span class="hm-pick-num" aria-hidden="true">1</span>
          <span class="hm-pick-name">Human</span>
          <span class="hm-pick-desc">Like a normal person. Plain language, real stakes, zero acronyms.</span>
        </button>
        <button type="button" class="hm-pick-tile" data-pick-mode="nerd">
          <span class="hm-pick-num hm-pick-num--mono" aria-hidden="true">0<span class="hm-blink">_</span></span>
          <span class="hm-pick-name">Nerd</span>
          <span class="hm-pick-desc">Obviously. Arrays start at zero. Show me the guts, specs, and source.</span>
        </button>
      </div>
      <div class="hm-doorway-hint">
        <span>Tip: press <strong>1</strong> or <strong>0</strong> on your keyboard</span>
        <span>You can switch anytime in the top bar</span>
      </div>
    </div>
  </div>"""


def _render_home_mode_toast() -> str:
    """10-second themed toast with pause-on-hover and symmetric Go back? boomerang."""
    return """<div class="hm-toast" id="home-mode-toast" role="status" aria-live="polite" aria-hidden="true">
    <div class="hm-toast-body">
      <div class="hm-toast-copy">
        <strong class="hm-toast-title" id="home-mode-toast-title"></strong>
        <span class="hm-toast-sub" id="home-mode-toast-sub"></span>
      </div>
      <div class="hm-toast-actions">
        <button type="button" class="hm-toast-cta" id="home-mode-toast-cta"></button>
        <button type="button" class="hm-toast-close" id="home-mode-toast-close" aria-label="Dismiss">&times;</button>
      </div>
    </div>
    <div class="hm-toast-track" aria-hidden="true">
      <div class="hm-toast-bar" id="home-mode-toast-bar"></div>
    </div>
  </div>"""


def _render_tweet_exhibit(
    *,
    kicker: str,
    author: str,
    handle: str,
    quote_html: str,
    meta_html: str,
    status_label: str,
    footnote_html: str,
    fn_num: int,
    fn_id: str,
    fnref_id: str,
    aria_label: str = "Archived post by Michael (@mgrczyk) on X.com",
    fn_aria_label: str = "Footnote {num}: About Michael Graczyk (@mgrczyk)",
    indent: str = "        ",
) -> str:
    """Render an archival primary-source tweet exhibit figure and linked footnote."""
    esc = lambda value: html.escape(str(value), quote=True)
    esc_text = lambda value: html.escape(str(value))
    avatar_initial = esc_text(author.strip()[:1].upper() or "M")
    fn_label = fn_aria_label.format(num=fn_num)
    verified_svg = (
        '<svg class="tweet-exhibit-verified" viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">'
        '<path fill="currentColor" d="M22.25 12c0-1.43-.88-2.67-2.19-3.34.46-1.39.2-2.9-.81-3.91s-2.52-1.27-3.91-.81'
        'c-.66-1.31-1.91-2.19-3.34-2.19s-2.67.88-3.33 2.19c-1.4-.46-2.91-.2-3.92.81s-1.26 2.52-.8 3.91'
        'c-1.31.67-2.2 1.91-2.2 3.34s.89 2.67 2.2 3.34c-.46 1.39-.21 2.9.8 3.91s2.52 1.26 3.91.81'
        'c.67 1.31 1.91 2.19 3.34 2.19s2.68-.88 3.34-2.19c1.39.45 2.9.2 3.91-.81s1.27-2.52.81-3.91'
        'c1.31-.67 2.19-1.91 2.19-3.34zm-11.71 4.2L6.8 12.46l1.41-1.42 2.26 2.26 4.8-5.23 1.47 1.36-6.2 6.77z"/>'
        "</svg>"
    )
    return (
        f'{indent}<figure class="tweet-exhibit" aria-label="{esc(aria_label)}">\n'
        f'{indent}  <div class="tweet-exhibit-eyebrow">\n'
        f'{indent}    <span class="tweet-exhibit-dot" aria-hidden="true"></span>\n'
        f'{indent}    <span class="tweet-exhibit-kicker">{esc_text(kicker)}</span>\n'
        f"{indent}  </div>\n"
        f'{indent}  <div class="tweet-exhibit-author-row">\n'
        f'{indent}    <span class="tweet-exhibit-avatar" aria-hidden="true">{avatar_initial}</span>\n'
        f'{indent}    <div class="tweet-exhibit-identity">\n'
        f'{indent}      <div class="tweet-exhibit-name-line">\n'
        f'{indent}        <span class="tweet-exhibit-author">{esc_text(author)}</span>\n'
        f"{indent}        {verified_svg}\n"
        f'{indent}        <sup class="fn-ref"><a href="#{esc(fn_id)}" id="{esc(fnref_id)}" aria-label="{esc(fn_label)}">{fn_num}</a></sup>\n'
        f"{indent}      </div>\n"
        f'{indent}      <span class="tweet-exhibit-handle">{esc_text(handle)}</span>\n'
        f"{indent}    </div>\n"
        f"{indent}  </div>\n"
        f"{indent}  {quote_html}\n"
        f'{indent}  <figcaption class="tweet-exhibit-meta">\n'
        f"{indent}    <span>{meta_html}</span>\n"
        f'{indent}    <span class="tweet-exhibit-status">{esc_text(status_label)}</span>\n'
        f"{indent}  </figcaption>\n"
        f"{indent}</figure>\n"
        f'{indent}<aside id="{esc(fn_id)}" class="section-footnote tweet-exhibit-footnote" aria-label="Footnote {fn_num}">\n'
        f'{indent}  <span class="fn-num" aria-hidden="true">{fn_num}</span>\n'
        f"{indent}  {footnote_html}\n"
        f'{indent}  <a class="fn-back" href="#{esc(fnref_id)}" aria-label="Back to quoted post">↩</a>\n'
        f"{indent}</aside>"
    )


def _render_home_human_panel(*, content_dir: pathlib.Path = DEFAULT_CONTENT_DIR) -> str:
    """Render the plain-human broadsheet view directly inside `/` from `manifesto.json`.

    Uses `hm-human-*` class names so the rendered `/` HTML stays free of any
    unlisted-route identifier or link, leaving `/manifesto` untouched and unlisted.
    """
    source_path = pathlib.Path(content_dir) / "manifesto.json"
    data = json.loads(source_path.read_text(encoding="utf-8"))

    esc_text = lambda value: html.escape(str(value))

    hero = data["hero"]
    anchor_quote = data["anchor_quote"]
    electricity = data["electricity"]
    commons = data["commons"]
    veto = data["veto"]
    closing = data["closing"]

    electricity_cards_html = "\n".join(
        f"""          <article class="hm-human-card">
            <span class="hm-human-card-num">{esc_text(card["num"])}</span>
            <h3 class="hm-human-card-title">{esc_text(card["title"])}</h3>
            <p class="hm-human-card-body">{esc_text(card["body"])}</p>
          </article>"""
        for card in electricity["cards"]
    )

    commons_paras_html = "\n".join(
        f"        <p>{esc_text(p)}</p>" for p in commons["paragraphs"]
    )

    commons_pillars_html = "\n".join(
        f"""          <article class="hm-human-pillar">
            <span class="hm-human-card-num">{esc_text(pillar["num"])}</span>
            <h3 class="hm-human-pillar-title">{esc_text(pillar["title"])}</h3>
            <p class="hm-human-pillar-body">{esc_text(pillar["body"])}</p>
          </article>"""
        for pillar in commons["pillars"]
    )

    veto_paras_html = "\n".join(
        f"        <p>{esc_text(p)}</p>" for p in veto["paragraphs"]
    )

    tweet_data = veto["tweet_exhibit"]
    veto_tweet_html = _render_tweet_exhibit(
        kicker=tweet_data["kicker"],
        author=tweet_data["author"],
        handle=tweet_data["handle"],
        quote_html=f'<blockquote class="tweet-exhibit-quote">{esc_text(tweet_data["quote"])}</blockquote>',
        meta_html=esc_text(tweet_data["meta"]),
        status_label="Subsequently deleted",
        footnote_html=f'<p class="fn-body">{esc_text(tweet_data["footnote"])}</p>',
        fn_num=2,
        fn_id="fn-mgrczyk-human",
        fnref_id="fnref-mgrczyk-human",
        indent="        ",
    )

    veto_lines_html = "\n".join(
        f"""          <li class="hm-human-line-item">
            <span class="hm-human-line-dot" aria-hidden="true"></span>
            <div class="hm-human-line-copy">
              <strong>{esc_text(item["label"])}</strong>
              <p>{esc_text(item["body"])}</p>
            </div>
          </li>"""
        for item in veto["lines"]
    )

    closing_paras_html = "\n".join(
        f"        <p>{esc_text(p)}</p>" for p in closing["paragraphs"]
    )

    return f"""<div id="home-mode-human" class="home-mode-panel hm-human-panel" data-home-panel="human" hidden>
    <article class="hm-human-article">
      <section class="hm-human-hero hm-human-measure">
        <p class="hm-human-kicker">{esc_text(hero["kicker"])}</p>
        <h1 class="hm-human-h1">{esc_text(hero["headline"])}</h1>
        <p class="hm-human-deck">{esc_text(hero["deck"])}</p>
        <p class="hm-human-reading-note">{esc_text(hero["reading_note"])}</p>
      </section>

      <section class="hm-human-section hm-human-measure" aria-label="Core conviction">
        <blockquote class="hm-human-pullquote">
          <p>{esc_text(anchor_quote["text"])}</p>
        </blockquote>
      </section>

      <section class="hm-human-section hm-human-measure" aria-labelledby="hm-section-electricity">
        <p class="hm-human-section-kicker">{esc_text(electricity["kicker"])}</p>
        <h2 id="hm-section-electricity" class="hm-human-h2">{esc_text(electricity["heading"])}</h2>
        <blockquote class="hm-human-featured-quote">
          <p>{esc_text(electricity["quote"])}</p>
        </blockquote>
        <p class="hm-human-prose-lead">{esc_text(electricity["lead"])}</p>
        <div class="hm-human-card-stack">
{electricity_cards_html}
        </div>
      </section>

      <hr class="hm-human-rule hm-human-measure" aria-hidden="true">

      <section class="hm-human-section" aria-labelledby="hm-section-commons">
        <div class="hm-human-measure">
          <p class="hm-human-section-kicker">{esc_text(commons["kicker"])}</p>
          <h2 id="hm-section-commons" class="hm-human-h2">{esc_text(commons["heading"])}<sup class="fn-ref"><a href="#fn-zero-degrees-human" id="fnref-zero-degrees-human" aria-label="Footnote 1: Zero Degrees and the +3°C climate threshold">1</a></sup></h2>
          <div class="hm-human-prose">
{commons_paras_html}
          </div>
        </div>
        <div class="hm-human-pillar-wrap">
          <div class="hm-human-pillar-grid">
{commons_pillars_html}
          </div>
        </div>
        <div class="hm-human-measure">
          <blockquote class="hm-human-pullquote hm-human-pullquote-closer">
            <p>{esc_text(commons["closer"])}</p>
          </blockquote>
          <aside id="fn-zero-degrees-human" class="section-footnote" aria-label="Footnote 1">
            <span class="fn-num" aria-hidden="true">1</span>
            <p class="fn-body">{esc_text(commons["footnote"])}</p>
            <a class="fn-back" href="#fnref-zero-degrees-human" aria-label="Back to heading">↩</a>
          </aside>
        </div>
      </section>

      <hr class="hm-human-rule hm-human-measure" aria-hidden="true">

      <section class="hm-human-section hm-human-measure" aria-labelledby="hm-section-veto">
        <p class="hm-human-section-kicker">{esc_text(veto["kicker"])}</p>
        <h2 id="hm-section-veto" class="hm-human-h2">{esc_text(veto["heading"])}</h2>
        <div class="hm-human-prose">
{veto_paras_html}
        </div>
{veto_tweet_html}
        <ul class="hm-human-lines" role="list">
{veto_lines_html}
        </ul>
      </section>

      <section class="hm-human-section hm-human-measure" aria-labelledby="hm-section-closing">
        <div class="hm-human-closing-card">
          <p class="hm-human-section-kicker">{esc_text(closing["kicker"])}</p>
          <h2 id="hm-section-closing" class="hm-human-h2 hm-human-closing-h2">{esc_text(closing["heading"])}</h2>
          <div class="hm-human-prose">
{closing_paras_html}
          </div>
          <p class="hm-human-signoff">{esc_text(closing["signoff"])}</p>
        </div>
      </section>
    </article>

    <div class="hm-human-footer" role="contentinfo">
      <div class="hm-human-footer-inner hm-human-measure">
        <p class="hm-human-footer-label">WolfePack &middot; Plain Language Edition</p>
        <p class="hm-human-footer-note">Curious how it&rsquo;s built under the hood? Use the switcher at the top anytime to flip over to the technical version.</p>
        <button type="button" class="hm-human-footer-btn" data-switch-home-mode="nerd">0 &middot; Nerd &rarr;</button>
      </div>
    </div>
  </div>"""


def _render_landing_page(
    posts: list[BlogPost],
    docs: list[DocPage],
    *,
    base_url: str = DEFAULT_SITE_BASE_URL,
    ticker_seed: dict[str, Any] | None = None,
    copy: dict[str, dict[str, str]] | None = None,
    copy_manifest: dict[str, Any] | None = None,
    content_dir: pathlib.Path = DEFAULT_CONTENT_DIR,
) -> str:
    resolved_ticker = ticker_seed if ticker_seed is not None else _compute_ticker_seed()
    ticker_html = _render_commit_ticker(resolved_ticker)
    # Curate 6 signature stories covering local sovereignty, vision, local GPU, speed, and context savings
    featured_numbers = ("13", "10", "12", "06", "02", "01")
    post_by_num = {p.number: p for p in posts}
    featured_posts = [post_by_num[n] for n in featured_numbers if n in post_by_num]
    if len(featured_posts) < 6:
        for p in posts:
            if p not in featured_posts:
                featured_posts.append(p)
            if len(featured_posts) >= 6:
                break

    story_ledger_html = "\n".join(
        f"""<a class="archive-row" href="{html.escape(p.route, quote=True)}">
          <span>
            <span class="archive-row-meta">{html.escape(p.number)} &middot; {html.escape(p.category)} &middot; {html.escape(p.reading_time)}</span>
            <span class="archive-row-title">{html.escape(p.title.replace("$0 ", "Local "))}</span>
          </span>
          <span class="reading-arrow" aria-hidden="true">Read &rarr;</span>
        </a>"""
        for p in featured_posts
    )

    featured_docs = docs[:6]
    doc_ledger_html = "\n".join(
        f"""<a class="archive-row" href="{html.escape(d.route, quote=True)}">
          <span>
            <span class="archive-row-meta">{html.escape(d.group)} &middot; {html.escape(d.reading_time)}</span>
            <span class="archive-row-title">{html.escape(d.title)}</span>
          </span>
          <span class="reading-arrow" aria-hidden="true">Explore &rarr;</span>
        </a>"""
        for d in featured_docs
    )

    chat_hero_fig = _render_product_shot_figure(
        stem="chat",
        figure_label="FIG 01 // COMMAND POST & HTML REPORT CARDS",
        title="WolfeDen Command Post & Live HTML Executive Cards",
        caption="Unified desktop sidebar with live Den Lead, nested Alpha-to-Beta-to-Pup threads, tool activity summaries, and theme-aware HTML report cards rendered directly inside chat.",
        alt_dark="WolfeDen desktop Command Post in dark theme showing the unified sidebar, active Den Lead thread, and a live HTML executive sprint report card",
        alt_light="WolfeDen desktop Command Post in light theme showing the unified sidebar, active Den Lead thread, and a live HTML executive sprint report card",
        width=2160,
        height=1350,
        extra_class="product-shot-figure--hero",
    )
    cards_fig = _render_product_shot_figure(
        stem="cards",
        figure_label="FIG 02 // INTERACTIVE ACTION CARDS & TIER-3 LOCKS",
        title="Interactive Decision & Tier-3 Approval Cards",
        caption="Structured action cards with context pills, recommended rationales, optional rollout notes, and server-enforced human-only approval gates.",
        alt_dark="WolfeDen desktop chat in dark theme displaying an interactive Tier-3 action card with recommended rollout option and human-only approval controls",
        alt_light="WolfeDen desktop chat in light theme displaying an interactive Tier-3 action card with recommended rollout option and human-only approval controls",
        width=2160,
        height=1350,
    )
    bridge_fig = _render_product_shot_figure(
        stem="bridge",
        figure_label="FIG 03 // CROSS-PROJECT #BRIDGE & DISPATCH CARDS",
        title="Cross-Project #bridge & Dispatch Cards",
        caption="Audited Alpha-to-Alpha handoffs across isolated Project Packs with live Den capacity quotes, one-click Dispatch or Inbox queueing, and Send Now or Send Later holds.",
        alt_dark="WolfeDen desktop chat in dark theme showing an interactive cross-project #bridge dispatch card with live capacity checks and a held Send Later message",
        alt_light="WolfeDen desktop chat in light theme showing an interactive cross-project #bridge dispatch card with live capacity checks and a held Send Later message",
        width=2160,
        height=1350,
    )
    tasks_fig = _render_product_shot_figure(
        stem="tasks",
        figure_label="FIG 04 // TASKS & BEADS COCKPIT",
        title="Tasks & Beads Cockpit",
        caption="Kanban task flow, active Initiatives, and git-native Beads dependencies tracked across parallel agent worktrees.",
        alt_dark="WolfeDen desktop Tasks and Beads Cockpit in dark theme displaying the Kanban board and active Initiatives",
        alt_light="WolfeDen desktop Tasks and Beads Cockpit in light theme displaying the Kanban board and active Initiatives",
        width=2160,
        height=1350,
    )
    fleet_fig = _render_product_shot_figure(
        stem="fleet",
        figure_label="FIG 05 // LIVE QUOTAS & FREE LOCAL GPU SAVINGS",
        title="Pack Usage & Free Local GPU Savings",
        caption="Live multi-provider quota pacing alongside free local GPU run savings so cloud capacity stays reserved for hard reasoning.",
        alt_dark="WolfeDen desktop Pack Usage dashboard in dark theme showing live multi-provider quotas and free local GPU savings",
        alt_light="WolfeDen desktop Pack Usage dashboard in light theme showing live multi-provider quotas and free local GPU savings",
        width=2160,
        height=1350,
    )

    term_runtime = _term_button(
        "Runtime",
        term="Runtime",
        definition="The engine on your own computer that runs your AI models, files, tools, and guardrails. Own it, and you can swap models anytime without handing control to a cloud company.",
        href="/docs/concepts/agent-os-runtime",
    )
    term_sovereignty = _term_button(
        "sovereignty",
        term="sovereignty",
        definition="Keeping your AI helpers, files, habits, and history under your own roof — so no cloud company can raise prices, change the rules, or lock you out.",
        href="/docs/concepts/agent-os-runtime",
    )
    term_sovereign = _term_button(
        "sovereign",
        term="sovereignty",
        definition="Keeping your AI helpers, files, habits, and history under your own roof — so no cloud company can raise prices, change the rules, or lock you out.",
        href="/docs/concepts/agent-os-runtime",
    )
    term_frontier_cloud_cap = _term_button(
        "Frontier cloud",
        term="frontier cloud",
        definition="Big, rented AI brains (like Claude, Gemini, or GPT) that live in corporate data centers and charge you by usage. Great for hard problems, pricey for everyday chores.",
        href="/docs/concepts/frontier-cloud-tokens",
    )
    term_open_weight = _term_button(
        "open-weight",
        term="open-weight",
        definition="AI models whose brain files are free to download and run privately on your own computer — no subscription, no internet required, nobody peeking at your work.",
        href="/docs/concepts/local-silicon-open-weight",
    )
    term_tokens = _term_button(
        "tokens",
        term="tokens",
        definition="The tiny pieces of words AI reads and writes. Cloud companies bill you for every token — like paying a utility meter for each sentence.",
        href="/docs/concepts/frontier-cloud-tokens",
    )
    term_token = _term_button(
        "token",
        term="tokens",
        definition="The tiny pieces of words AI reads and writes. Cloud companies bill you for every token — like paying a utility meter for each sentence.",
        href="/docs/concepts/frontier-cloud-tokens",
    )
    term_harness = _term_button(
        "harness",
        term="harness",
        definition="The rules, tools, and guardrails around an AI model that let it actually work with files and scripts on your computer instead of just chatting in a browser.",
        href="/docs/concepts/agent-os-runtime",
    )
    term_agent_os = _term_button(
        "Agent OS",
        term="Agent OS",
        definition="A local-first command post that coordinates multiple AI helpers across your projects — tracking tasks, memory, costs, and human approvals in one place.",
        href="/docs/concepts/agent-os-runtime",
    )
    term_local_silicon = _term_button(
        "local silicon",
        term="local silicon",
        definition="The computer chip and memory you already own — your laptop, desktop GPU, or Mac — doing everyday AI work right at your desk with zero API fees.",
        href="/docs/concepts/local-silicon-open-weight",
    )
    term_federation = _term_button(
        "decentralized federation",
        term="decentralized federation",
        definition="An opt-in peer network where independent builders pool spare computing power directly with one another — no central cloud landlord controlling the cluster, pricing, or kill switch.",
        href="/docs/concepts/decentralized-federation",
    )
    term_idle_compute = _term_button(
        "idle compute",
        term="idle compute",
        definition="The spare GPU, memory, and CPU capacity sitting unused on laptops, desktops, Macs, and workstations roughly 18+ hours a day — already manufactured and ready to run useful work instead of collecting dust.",
        href="/docs/concepts/decentralized-federation",
    )

    # Founder Mode Phase 1 (wp-643.39): editable copy comes from
    # site/content/landing.json; `{{term:Label}}` tokens in inline values resolve to
    # the tooltip buttons above, which stay defined here.
    term_map = {
        "Runtime": term_runtime,
        "sovereignty": term_sovereignty,
        "sovereign": term_sovereign,
        "Frontier cloud": term_frontier_cloud_cap,
        "open-weight": term_open_weight,
        "tokens": term_tokens,
        "token": term_token,
        "harness": term_harness,
        "Agent OS": term_agent_os,
        "local silicon": term_local_silicon,
        "decentralized federation": term_federation,
        "idle compute": term_idle_compute,
    }
    if copy is None:
        copy = _load_site_copy(DEFAULT_CONTENT_DIR)["landing"]
    if copy_manifest is None:
        copy_manifest = {}
    stamped = _page_copy_stamper("landing", copy, copy_manifest, term_map)
    s2_tweet_html = _render_tweet_exhibit(
        kicker="Primary Source · X.com · Archived (Deleted)",
        author="Michael",
        handle="@mgrczyk",
        quote_html=stamped("blockquote", "s2.tweet_quote", attrs='class="tweet-exhibit-quote"'),
        meta_html="3:15 PM &middot; 12/22/26 &middot; 417 Views",
        status_label="Subsequently deleted",
        footnote_html=stamped("p", "s2.tweet_footnote", attrs='class="fn-body"'),
        fn_num=1,
        fn_id="fn-mgrczyk",
        fnref_id="fnref-mgrczyk",
        indent="          ",
    )

    # NOTE (wp-643.39): a few elements below stay hardcoded on purpose because
    # tests/test_website_core.py pins their exact literal markup: the hero <h1>
    # (`<h1>AI Is Here. <em>Own the ...Runtime...</em>...</h1>`), the .index-gutter
    # divs / .index-src spans, the TOC rail links, and the product-shot figures
    # (shared `_render_product_shot_figure` component). Everything else editable
    # comes from site/content/landing.json via `stamped(...)`.
    body = f"""
    <section class="ed-hero">
      <div class="container">
        <div class="masthead-dateline">
          <span class="masthead-rule" aria-hidden="true"></span>
          {stamped("span", "masthead.dateline")}
        </div>
        <h1>AI Is Here. <em>Own the {term_runtime}.</em> Build on Your Own Iron.</h1>
        {stamped("p", "hero.deck", attrs='class="ed-hero-deck"')}

        <div class="meta-ledger">
          <div class="meta-row">
            {stamped("span", "hero.meta.overview_key", attrs='class="meta-key"')}
            {stamped("span", "hero.meta.overview_value")}
          </div>
          <div class="meta-row">
            {stamped("span", "hero.meta.runs_on_key", attrs='class="meta-key"')}
            {stamped("span", "hero.meta.local", attrs='class="meta-local"')}
            <span class="meta-sep">|</span>
            {stamped("span", "hero.meta.providers", attrs='class="meta-providers"')}
          </div>
        </div>

        {ticker_html}

        <div class="hero-actions">
          {stamped("a", "hero.action.primary", attrs='class="btn btn-primary" href="#early-access"')}
          {stamped("a", "hero.action.secondary", attrs='class="btn-link-rule" href="#essay-start"')}
        </div>
      </div>
    </section>

    <div class="ed-essay-section" id="essay-start">
      <div class="container essay-grid">
        <aside class="toc-rail" aria-label="On this page">
          <p class="toc-title">On This Page</p>
          <ul class="toc-list essay-toc-list guide-toc-list">
            <li><a href="#s1" class="active"><span class="toc-num" aria-hidden="true">&rarr;</span>What WolfePack Is</a></li>
            <li><a href="#s2"><span class="toc-num" aria-hidden="true">&rarr;</span>Why Local-First Matters</a></li>
            <li><a href="#s3"><span class="toc-num" aria-hidden="true">&rarr;</span>How WolfePack Works</a></li>
            <li><a href="#architecture"><span class="toc-num" aria-hidden="true">&rarr;</span>From Harness to Agent OS</a></li>
            <li><a href="#federation"><span class="toc-num" aria-hidden="true">&rarr;</span>The Populist Data Center</a></li>
            <li><a href="#s5"><span class="toc-num" aria-hidden="true">&rarr;</span>Hybrid Pack &amp; Beta Nuances</a></li>
            <li><a href="#user-stories"><span class="toc-num" aria-hidden="true">&rarr;</span>Which Best Describes You?</a></li>
            <li><a href="#benchmarks"><span class="toc-num" aria-hidden="true">&rarr;</span>Live Production Proof</a></li>
            <li><a href="#early-access"><span class="toc-num" aria-hidden="true">&rarr;</span>Build With Us</a></li>
          </ul>
        </aside>

        <article class="essay measure">
          {stamped("p", "s1.kicker", attrs='class="sec-kicker" id="s1"')}
          {stamped("h2", "s1.heading")}
          {stamped("p", "s1.para1")}
          {stamped("p", "s1.para2")}

          <section class="packaged-box" aria-labelledby="packaged-heading">
            <div class="packaged-head">
              {stamped("span", "packaged.kicker", attrs='class="packaged-kicker"')}
              {stamped("h3", "packaged.heading", attrs='id="packaged-heading" class="packaged-title"')}
            </div>
            <ol class="packaged-grid">
              <li class="packaged-item">
                <span class="packaged-num" aria-hidden="true">01</span>
                <div class="packaged-item-body">
                  {stamped("strong", "packaged.item1.title")}
                  {stamped("span", "packaged.item1.sub")}
                </div>
              </li>
              <li class="packaged-item">
                <span class="packaged-num" aria-hidden="true">02</span>
                <div class="packaged-item-body">
                  {stamped("strong", "packaged.item2.title")}
                  {stamped("span", "packaged.item2.sub")}
                </div>
              </li>
              <li class="packaged-item">
                <span class="packaged-num" aria-hidden="true">03</span>
                <div class="packaged-item-body">
                  {stamped("strong", "packaged.item3.title")}
                  {stamped("span", "packaged.item3.sub")}
                </div>
              </li>
              <li class="packaged-item">
                <span class="packaged-num" aria-hidden="true">04</span>
                <div class="packaged-item-body">
                  {stamped("strong", "packaged.item4.title")}
                  {stamped("span", "packaged.item4.sub")}
                </div>
              </li>
              <li class="packaged-item">
                <span class="packaged-num" aria-hidden="true">05</span>
                <div class="packaged-item-body">
                  {stamped("strong", "packaged.item5.title")}
                  {stamped("span", "packaged.item5.sub")}
                </div>
              </li>
              <li class="packaged-item">
                <span class="packaged-num" aria-hidden="true">06</span>
                <div class="packaged-item-body">
                  {stamped("strong", "packaged.item6.title")}
                  {stamped("span", "packaged.item6.sub")}
                </div>
              </li>
            </ol>
          </section>

          <aside class="dossier-note kindred-note" aria-label="Kindred reading">
            <div class="dossier-head">
              {stamped("span", "kindred.name", attrs='class="dossier-name"')}
              {stamped("span", "kindred.domain", attrs='class="dossier-domain"')}
            </div>
            {stamped("p", "kindred.para")}
          </aside>

          <hr>
          {stamped("p", "s2.kicker", attrs='class="sec-kicker" id="s2"')}
          {stamped("h2", "s2.heading")}
          {stamped("p", "s2.para1")}

          <div class="electricity-callout" role="region" aria-labelledby="electricity-question">
            {stamped("p", "electricity.kicker", attrs='class="electricity-kicker"')}
            {stamped("blockquote", "electricity.quote", attrs='id="electricity-question" class="electricity-quote"')}
            <div class="electricity-beats">
              <div class="electricity-beat">
                <span class="electricity-num">01</span>
                {stamped("h3", "electricity.beat1.title")}
                {stamped("p", "electricity.beat1.body")}
              </div>
              <div class="electricity-beat">
                <span class="electricity-num">02</span>
                {stamped("h3", "electricity.beat2.title")}
                {stamped("p", "electricity.beat2.body")}
              </div>
              <div class="electricity-beat">
                <span class="electricity-num">03</span>
                {stamped("h3", "electricity.beat3.title")}
                {stamped("p", "electricity.beat3.body")}
              </div>
            </div>
          </div>

          {stamped("p", "s2.para2")}

{s2_tweet_html}

          <blockquote class="pullquote">
            {stamped("p", "pullquote.line", attrs='class="pullquote-line"')}
            {stamped("p", "pullquote.sub", attrs='class="pullquote-sub"')}
          </blockquote>

          {stamped("p", "s2.para3")}

          <hr>
          {stamped("p", "s3.kicker", attrs='class="sec-kicker" id="s3"')}
          {stamped("h2", "s3.heading")}

          <div class="index-ledger">
            <div class="index-row">
              <div class="index-gutter">
                <span class="index-num">01</span>
                <span class="index-src">Environment</span>
              </div>
              <div class="index-body">
                {stamped("h4", "s3.principle1.title")}
                {stamped("p", "s3.principle1.body")}
              </div>
            </div>

            <div class="index-row">
              <div class="index-gutter">
                <span class="index-num">02</span>
                <span class="index-src">Economics</span>
              </div>
              <div class="index-body">
                {stamped("h4", "s3.principle2.title")}
                {stamped("p", "s3.principle2.body")}
              </div>
            </div>

            <div class="index-row">
              <div class="index-gutter">
                <span class="index-num">03</span>
                <span class="index-src">Governance</span>
              </div>
              <div class="index-body">
                {stamped("h4", "s3.principle3.title")}
                {stamped("p", "s3.principle3.body")}
              </div>
            </div>

            <div class="index-row">
              <div class="index-gutter">
                <span class="index-num">04</span>
                <span class="index-src">Craft</span>
              </div>
              <div class="index-body">
                {stamped("h4", "s3.principle4.title")}
                {stamped("p", "s3.principle4.body")}
              </div>
            </div>
          </div>

          <div class="s3-glue" aria-label="From principles to living open-source Agent OS">
            {stamped("p", "s3.glue", attrs='class="s3-bridge-copy"')}
            <div class="s3-pillars">
              <div class="s3-pillar">
                {stamped("span", "s3.pillar1.tag", attrs='class="s3-pillar-tag"')}
                {stamped("h3", "s3.pillar1.title")}
                {stamped("p", "s3.pillar1.body")}
              </div>
              <div class="s3-pillar">
                {stamped("span", "s3.pillar2.tag", attrs='class="s3-pillar-tag"')}
                {stamped("h3", "s3.pillar2.title")}
                {stamped("p", "s3.pillar2.body")}
              </div>
              <div class="s3-pillar">
                {stamped("span", "s3.pillar3.tag", attrs='class="s3-pillar-tag"')}
                {stamped("h3", "s3.pillar3.title")}
                {stamped("p", "s3.pillar3.body")}
              </div>
            </div>
          </div>

          <hr>
          <section id="architecture" class="essay-anchor" aria-labelledby="s4-heading">
            {stamped("p", "s4.kicker", attrs='class="sec-kicker" id="s4"')}
            {stamped("h2", "s4.heading", attrs='id="s4-heading"')}
            {stamped("p", "s4.para1")}
            {stamped("p", "s4.para2")}

            <div class="ledger-table-wrap">
              <table class="ledger-table">
                <thead>
                  <tr>
                    <th scope="col">Layer</th>
                    <th scope="col">Browser Chat Box</th>
                    <th scope="col">Single Local Harness</th>
                    <th scope="col" class="col-os-head">WolfePack (Agent OS)</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td class="col-layer">Where work runs</td>
                    <td class="col-dim">Cloud sandbox, isolated from your files</td>
                    <td class="col-dim">One local repo, one terminal</td>
                    <td class="col-os">Write-fenced multi-repo Project Packs on your machine</td>
                  </tr>
                  <tr>
                    <td class="col-layer">Model sovereignty</td>
                    <td class="col-dim">Locked to 1 cloud vendor</td>
                    <td class="col-dim">Usually 1 CLI / provider</td>
                    <td class="col-os">Free local GPU first + automatic failover across Claude, Gemini, Codex &amp; OpenRouter</td>
                  </tr>
                  <tr>
                    <td class="col-layer">Deterministic rails</td>
                    <td class="col-dim">Prompt-and-pray</td>
                    <td class="col-dim">Ad-hoc scripts &amp; markdown</td>
                    <td class="col-os">Stdlib <code>source-index</code> (96.2% token cut), git-native Beads graphs, Zero-Drop Recovery</td>
                  </tr>
                  <tr>
                    <td class="col-layer">Human governance</td>
                    <td class="col-dim">Copy/paste manually</td>
                    <td class="col-dim">Per-command terminal prompts</td>
                    <td class="col-os">3-Tier permissions: Tier-3 secrets, deploys &amp; spend hard-locked to Human CEO</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>

          <hr>
          <section id="federation" class="federation-section essay-anchor" aria-labelledby="federation-heading">
            {stamped("p", "federation.kicker", attrs='class="sec-kicker"')}
            <h2 id="federation-heading">{stamped("span", "federation.heading")}<sup class="fn-ref"><a href="#fn-zero-degrees" id="fnref-zero-degrees" aria-label="Footnote 2: Zero Degrees and the +3°C climate threshold">2</a></sup></h2>
            {stamped("p", "federation.para1")}
            {stamped("p", "federation.para2")}

            <div class="federation-pillars" role="list" aria-label="Populist data center principles">
              <div class="federation-pillar" role="listitem">
                {stamped("span", "federation.pillar1.num", attrs='class="federation-pillar-num"')}
                {stamped("h3", "federation.pillar1.title")}
                {stamped("p", "federation.pillar1.body")}
              </div>
              <div class="federation-pillar" role="listitem">
                {stamped("span", "federation.pillar2.num", attrs='class="federation-pillar-num"')}
                {stamped("h3", "federation.pillar2.title")}
                {stamped("p", "federation.pillar2.body")}
              </div>
              <div class="federation-pillar" role="listitem">
                {stamped("span", "federation.pillar3.num", attrs='class="federation-pillar-num"')}
                {stamped("h3", "federation.pillar3.title")}
                {stamped("p", "federation.pillar3.body")}
              </div>
            </div>

            <div class="federation-roadmap" role="region" aria-label="Federation roadmap: available today versus building next">
              <div class="federation-stage is-today">
                <div class="federation-stage-head">
                  {stamped("span", "federation.stage_today.tag", attrs='class="federation-stage-tag"')}
                  {stamped("span", "federation.stage_today.status", attrs='class="federation-stage-status"')}
                </div>
                {stamped("p", "federation.stage_today.title", attrs='class="federation-stage-title"')}
                {stamped("p", "federation.stage_today.copy", attrs='class="federation-stage-copy"')}
              </div>
              <div class="federation-stage is-next">
                <div class="federation-stage-head">
                  {stamped("span", "federation.stage_next.tag", attrs='class="federation-stage-tag"')}
                  {stamped("span", "federation.stage_next.status", attrs='class="federation-stage-status"')}
                </div>
                {stamped("p", "federation.stage_next.title", attrs='class="federation-stage-title"')}
                {stamped("p", "federation.stage_next.copy", attrs='class="federation-stage-copy"')}
              </div>
            </div>

            {stamped("blockquote", "federation.thesis", attrs='class="federation-thesis"')}
            <aside id="fn-zero-degrees" class="section-footnote" aria-label="Footnote 2">
              <span class="fn-num" aria-hidden="true">2</span>
              {stamped("p", "federation.footnote", attrs='class="fn-body"')}
              <a class="fn-back" href="#fnref-zero-degrees" aria-label="Back to heading">↩</a>
            </aside>
          </section>

          <hr>
          {stamped("p", "s5.kicker", attrs='class="sec-kicker" id="s5"')}
          {stamped("h2", "s5.heading")}
          {stamped("p", "s5.para")}

          <div class="command-spine">
            <div class="spine-row is-ember">
              <div class="spine-node-col"><span class="spine-node" aria-hidden="true"></span></div>
              <div>
                {stamped("div", "spine.human_ceo.role", attrs='class="spine-role"')}
                {stamped("div", "spine.human_ceo.sub", attrs='class="spine-sub"')}
              </div>
              {stamped("div", "spine.human_ceo.desc", attrs='class="spine-desc"')}
            </div>

            <div class="spine-row">
              <div class="spine-node-col"><span class="spine-node" aria-hidden="true"></span></div>
              <div>
                {stamped("div", "spine.den_lead.role", attrs='class="spine-role"')}
                {stamped("div", "spine.den_lead.sub", attrs='class="spine-sub"')}
              </div>
              {stamped("div", "spine.den_lead.desc", attrs='class="spine-desc"')}
            </div>

            <div class="spine-row">
              <div class="spine-node-col"><span class="spine-node" aria-hidden="true"></span></div>
              <div>
                {stamped("div", "spine.project_alphas.role", attrs='class="spine-role"')}
                {stamped("div", "spine.project_alphas.sub", attrs='class="spine-sub"')}
              </div>
              {stamped("div", "spine.project_alphas.desc", attrs='class="spine-desc"')}
            </div>

            <div class="spine-row is-highlight">
              <div class="spine-node-col"><span class="spine-node" aria-hidden="true"></span></div>
              <div>
                {stamped("div", "spine.betas.role", attrs='class="spine-role"')}
                {stamped("div", "spine.betas.sub", attrs='class="spine-sub"')}
              </div>
              {stamped("div", "spine.betas.desc", attrs='class="spine-desc"')}
            </div>

            <div class="spine-row is-sage">
              <div class="spine-node-col"><span class="spine-node" aria-hidden="true"></span></div>
              <div>
                {stamped("div", "spine.pups.role", attrs='class="spine-role"')}
                {stamped("div", "spine.pups.sub", attrs='class="spine-sub"')}
              </div>
              {stamped("div", "spine.pups.desc", attrs='class="spine-desc"')}
            </div>
          </div>

          <div class="route-split">
            <div class="route-track">
              {stamped("div", "route.fast.label", attrs='class="route-track-lbl"')}
              {stamped("div", "route.fast.path", attrs='class="route-track-path"')}
              {stamped("div", "route.fast.note", attrs='class="route-track-note"')}
            </div>
            <div class="route-track epic">
              {stamped("div", "route.epic.label", attrs='class="route-track-lbl"')}
              {stamped("div", "route.epic.path", attrs='class="route-track-path"')}
              {stamped("div", "route.epic.note", attrs='class="route-track-note"')}
            </div>
          </div>
        </article>
      </div>
    </div>

    <section id="user-stories" class="user-stories-band" aria-labelledby="user-stories-heading">
      <div class="container">
        <div class="band-head">
          <div>
            {stamped("p", "stories.kicker", attrs='class="sec-kicker"')}
            {stamped("h2", "stories.heading", attrs='id="user-stories-heading"')}
          </div>
          {stamped("p", "stories.intro")}
        </div>

        <div class="story-tabs" role="tablist" aria-label="Which best describes you?">
          <button type="button" role="tab" id="story-tab-newcomer" class="story-tab is-active" aria-selected="true" aria-controls="story-panel-newcomer" tabindex="0">
            <span class="story-tab-num">01</span>
            {stamped("span", "stories.newcomer.tab_title", attrs='class="story-tab-title"')}
            {stamped("span", "stories.newcomer.tab_sub", attrs='class="story-tab-sub"')}
          </button>
          <button type="button" role="tab" id="story-tab-chat" class="story-tab" aria-selected="false" aria-controls="story-panel-chat" tabindex="-1">
            <span class="story-tab-num">02</span>
            {stamped("span", "stories.chat.tab_title", attrs='class="story-tab-title"')}
            {stamped("span", "stories.chat.tab_sub", attrs='class="story-tab-sub"')}
          </button>
          <button type="button" role="tab" id="story-tab-simple" class="story-tab" aria-selected="false" aria-controls="story-panel-simple" tabindex="-1">
            <span class="story-tab-num">03</span>
            {stamped("span", "stories.simple.tab_title", attrs='class="story-tab-title"')}
            {stamped("span", "stories.simple.tab_sub", attrs='class="story-tab-sub"')}
          </button>
          <button type="button" role="tab" id="story-tab-harness" class="story-tab" aria-selected="false" aria-controls="story-panel-harness" tabindex="-1">
            <span class="story-tab-num">04</span>
            {stamped("span", "stories.harness.tab_title", attrs='class="story-tab-title"')}
            {stamped("span", "stories.harness.tab_sub", attrs='class="story-tab-sub"')}
          </button>
        </div>

        <div class="story-panels">
          <div role="tabpanel" id="story-panel-newcomer" class="story-panel" aria-labelledby="story-tab-newcomer">
            {stamped("p", "stories.newcomer.lead", attrs='class="story-panel-lead"')}
            <div class="story-columns">
              <div class="story-col">
                <p class="story-col-label">Where you are today</p>
                <p>Headlines feel loud, privacy feels fragile, and you want to explore at your own pace without handing personal files to strangers or breaking something on your computer.</p>
              </div>
              <div class="story-col">
                <p class="story-col-label">What you can do with WolfePack</p>
                <p>Start privately on your own machine with a guided Den Lead, plain-English controls, zero cloud lock-in, and hard human-approval locks so AI never touches anything sensitive without your say-so.</p>
              </div>
              <div class="story-col">
                <p class="story-col-label">Your first 5 minutes</p>
                <p>Open WolfeDen, meet your guide in one calm chat window, pick a single practice folder, and ask it to summarize a document or plan a week &mdash; with zero cloud account required.</p>
              </div>
            </div>
          </div>

          <div role="tabpanel" id="story-panel-chat" class="story-panel" aria-labelledby="story-tab-chat" hidden>
            {stamped("p", "stories.chat.lead", attrs='class="story-panel-lead"')}
            <div class="story-columns">
              <div class="story-col">
                <p class="story-col-label">Where you are today</p>
                <p>You keep ten chat tabs open, copy and paste drafts back into your files, and lose great context the moment a conversation scrolls too long or resets.</p>
              </div>
              <div class="story-col">
                <p class="story-col-label">What you can do with WolfePack</p>
                <p>Graduate from copy-pasting chat tabs into a calm workspace where agents remember your projects, organize real tasks, and save you from repeating context every morning.</p>
              </div>
              <div class="story-col">
                <p class="story-col-label">Your first 5 minutes</p>
                <p>Point WolfeDen at one real folder, set two plain-English preferences once, and hand off a task list &mdash; your notes, decisions, and follow-ups stay organized side by side.</p>
              </div>
            </div>
          </div>

          <div role="tabpanel" id="story-panel-simple" class="story-panel" aria-labelledby="story-tab-simple" hidden>
            {stamped("p", "stories.simple.lead", attrs='class="story-panel-lead"')}
            <div class="story-columns">
              <div class="story-col">
                <p class="story-col-label">Where you are today</p>
                <p>You bounce between terminal panes, worry about agents overwriting each other&rsquo;s edits, and keep hitting sudden rate limits on a single provider.</p>
              </div>
              <div class="story-col">
                <p class="story-col-label">What you can do with WolfePack</p>
                <p>Stop babysitting terminals and burning through one provider&rsquo;s quota: get isolated git worktrees, live checklists, Send Now / Send Later queues, automatic local GPU spillover, and multi-provider failover.</p>
              </div>
              <div class="story-col">
                <p class="story-col-label">Your first 5 minutes</p>
                <p>Connect your existing CLI subscriptions alongside a free local model, kick off two isolated tasks in parallel, and track both cleanly from desktop, iPad, or phone.</p>
              </div>
            </div>
          </div>

          <div role="tabpanel" id="story-panel-harness" class="story-panel" aria-labelledby="story-tab-harness" hidden>
            {stamped("p", "stories.harness.lead", attrs='class="story-panel-lead"')}
            <div class="story-columns">
              <div class="story-col">
                <p class="story-col-label">Where you are today</p>
                <p>You know deterministic rails beat prompt soup, but maintaining custom task state, read-only reviewers, cross-repo routing, and GPU slot limits takes weeks away from shipping.</p>
              </div>
              <div class="story-col">
                <p class="story-col-label">What you can do with WolfePack</p>
                <p>Skip reinventing the plumbing: get git-native Beads task graphs, Monolith Freeze &amp; read-only Reviewer Pups, cross-project <code>#bridge</code>, zero-drop compaction recovery, and hybrid free local + frontier routing out of the box.</p>
              </div>
              <div class="story-col">
                <p class="story-col-label">Your first 5 minutes</p>
                <p>Explore the Architecture docs and 20 Concepts, inspect the deterministic <code>source-index</code> contract, and plug your own repos and model stack into WolfeDen&rsquo;s Project Pack layout.</p>
              </div>
            </div>
          </div>
        </div>
      </div>
    </section>

    <section id="product-preview" class="product-shot-band" aria-labelledby="product-preview-heading">
      <div class="container">
        <div class="band-head">
          <div>
            {stamped("p", "preview.kicker", attrs='class="sec-kicker"')}
            {stamped("h2", "preview.heading", attrs='id="product-preview-heading"')}
          </div>
          {stamped("p", "preview.intro")}
        </div>

        <div class="product-shot-showcase">
          {chat_hero_fig}
          <div class="product-shot-grid">
            {cards_fig}
            {bridge_fig}
            {tasks_fig}
            {fleet_fig}
          </div>
          <aside class="product-shot-mobile-note" aria-label="iOS and iPadOS companion app status">
            <div class="product-shot-mobile-note-body">
              {stamped("p", "preview.fig04_label", attrs='class="product-shot-label"')}
              <p class="product-shot-mobile-note-text">
                Desktop screenshots shown above. A dedicated native <strong>iOS &amp; iPadOS companion app</strong> for mobile status scans, Tier-3 approvals, and push alerts is actively in progress &mdash; and today you can already reach your local WolfeDen from mobile browsers over private LAN or Tailscale.
              </p>
            </div>
            <div class="product-shot-mobile-note-actions">
              <a class="btn btn-primary btn-sm" href="/download">Download for Desktop &rarr;</a>
              <a class="btn-link-rule" href="https://github.com/dion-hagan/wolfepack" target="_blank" rel="noopener noreferrer">View on GitHub &rarr;</a>
            </div>
          </aside>
        </div>
      </div>
    </section>

    <section id="benchmarks" class="telemetry-band" aria-labelledby="benchmarks-heading">
      <div class="container">
        <div class="band-head">
          <div>
            {stamped("p", "benchmarks.kicker", attrs='class="sec-kicker"')}
            {stamped("h2", "benchmarks.heading", attrs='id="benchmarks-heading"')}
          </div>
          {stamped("p", "benchmarks.intro")}
        </div>

        <div class="telemetry-strip">
          <div class="stat-cell">
            <span class="stat-val">96.2%</span>
            {stamped("span", "benchmarks.stat1_label", attrs='class="stat-lbl"')}
            <span class="stat-det">175k &rarr; 6.7k tok via deterministic source-index + codeexec</span>
          </div>
          <div class="stat-cell sage">
            <span class="stat-val">99.75%</span>
            {stamped("span", "benchmarks.stat2_label", attrs='class="stat-lbl"')}
            <span class="stat-det">$231.53 in cloud API fees avoided across 63 RTX 5090 runs</span>
          </div>
          <div class="stat-cell teal">
            <span class="stat-val">70ms</span>
            {stamped("span", "benchmarks.stat3_label", attrs='class="stat-lbl"')}
            <span class="stat-det">100&times; faster session scans on phone &amp; iPad</span>
          </div>
          <div class="stat-cell">
            <span class="stat-val">0s</span>
            {stamped("span", "benchmarks.stat4_label", attrs='class="stat-lbl"')}
            <span class="stat-det">Fire-and-forget async delegation with warm idle bells</span>
          </div>
          <div class="stat-cell sage">
            <span class="stat-val">7.4s</span>
            {stamped("span", "benchmarks.stat5_label", attrs='class="stat-lbl"')}
            <span class="stat-det">Clock-aligned self-restart with zero dropped runs</span>
          </div>
        </div>
      </div>
    </section>

    <section id="early-access" class="community-band" aria-labelledby="waitlist-heading">
      <div class="container waitlist-grid">
        <div>
          {stamped("p", "early.kicker", attrs='class="sec-kicker"')}
          {stamped("h2", "early.heading", attrs='id="waitlist-heading" class="community-title"')}
          {stamped("p", "early.copy", attrs='class="community-copy"')}

          <div class="reading-index">
            <a class="reading-row" href="/blog">
              <span>{stamped("span", "early.reading_blog_title", attrs='class="reading-title"')}<span class="reading-meta">{len(posts)} real sprint stories &amp; retros</span></span>
              <span class="reading-arrow">Read &rarr;</span>
            </a>
            <a class="reading-row" href="/docs">
              <span>{stamped("span", "early.reading_docs_title", attrs='class="reading-title"')}<span class="reading-meta">{len(docs)} guides &middot; Architecture, Hybrid Pack &amp; permissions</span></span>
              <span class="reading-arrow">Explore &rarr;</span>
            </a>
            <a class="reading-row" href="/founder">
              <span>{stamped("span", "early.reading_founder_title", attrs='class="reading-title"')}<span class="reading-meta">Harvard CS &middot; Airbnb CI/CD &rarr; WolfeDen ADLC</span></span>
              <span class="reading-arrow">Read &rarr;</span>
            </a>
          </div>
        </div>

        <form id="waitlist-form" class="wl-form" action="/api/waitlist" method="post" novalidate>
          {stamped("div", "early.wl_kicker", attrs='class="wl-kicker"')}
          <div class="field">
            <label for="wl-email">Email address <span aria-hidden="true">*</span></label>
            <input id="wl-email" name="email" type="email" required maxlength="254" autocomplete="email" placeholder="you@independent.dev">
          </div>
          <div class="field">
            <label for="wl-role">What are you building? <span class="field-opt">(optional)</span></label>
            <input id="wl-role" name="role" type="text" maxlength="120" autocomplete="organization-title" placeholder="Indie hacker, ex-industry eng, local-AI studio...">
          </div>
          <div class="field">
            <label for="wl-stack">Providers &amp; local silicon <span class="field-opt">(optional)</span></label>
            <input id="wl-stack" name="stack" type="text" maxlength="240" placeholder="Claude Code + Codex + laptop GPU / Mac / RTX 5090">
          </div>
          <div class="hp-field" aria-hidden="true">
            <label for="wl-website">Website</label>
            <input id="wl-website" name="website" type="text" tabindex="-1" autocomplete="off">
          </div>
          {stamped("button", "early.wl_submit", attrs='type="submit" class="btn btn-primary btn-block"')}
          <div id="waitlist-status" class="form-status" role="status" aria-live="polite"></div>
          {stamped("div", "early.wl_foot", attrs='class="wl-foot"')}
        </form>
      </div>
    </section>

    <section class="ed-archive-band" aria-label="Featured stories and documentation">
      <div class="container ed-archive-grid">
        <div>
          <div class="ed-archive-head">
            {stamped("h3", "archive.stories_heading")}
            <a class="ed-archive-more" href="/blog">All {len(posts)} stories &rarr;</a>
          </div>
          <div class="archive-ledger">
            {story_ledger_html}
          </div>
        </div>
        <div>
          <div class="ed-archive-head">
            {stamped("h3", "archive.docs_heading")}
            <a class="ed-archive-more" href="/docs/concepts">20 Concepts &rarr;</a>
          </div>
          <div class="archive-ledger">
            {doc_ledger_html}
          </div>
        </div>
      </div>
    </section>
    """

    human_panel_html = _render_home_human_panel(content_dir=content_dir)
    combined_body = (
        f'<div id="home-mode-nerd" class="home-mode-panel" data-home-panel="nerd">\n'
        f"{body}\n"
        f"</div>\n"
        f"{human_panel_html}"
    )

    return _render_shell(
        title="WolfePack — Sovereign Agent OS & Multi-Provider Command Post (Early Access)",
        description=(
            "Own the runtime and build on your own iron. Command Claude Code, Gemini/Antigravity, "
            "Codex, OpenRouter, and free local models on whatever RAM or VRAM you have from one sovereign Agent OS."
        ),
        body_html=combined_body,
        active_nav="home",
        og_image="/assets/blog-index-hero.jpg",
        canonical_path="/",
        base_url=base_url,
        body_class="has-home-mode",
        head_scripts=(_static_asset_url("home-mode-init.js"),),
        header_extra_html=_render_home_mode_switcher(),
        after_main_html=_render_home_mode_doorway() + "\n  " + _render_home_mode_toast(),
        extra_scripts=(_static_asset_url("home-mode.js"),),
    )


def _render_founder_page(
    posts: list[BlogPost],
    *,
    base_url: str = DEFAULT_SITE_BASE_URL,
    copy: dict[str, dict[str, str]] | None = None,
    copy_manifest: dict[str, Any] | None = None,
) -> str:
    """Render the `/founder` origin story: Airbnb Production Infrastructure -> ADLC."""
    post_13 = next((p for p in posts if p.number == "13"), None)
    post_13_route = (
        post_13.route
        if post_13 is not None
        else "/blog/owning-your-own-engine-local-ai-cloud-freedom-and-pack-stride"
    )
    post_13_title = (
        post_13.title
        if post_13 is not None
        else "Owning Your Own Engine: Local AI, Cloud Freedom, and Finding Your Pack Stride"
    )
    escaped_post_13_route = html.escape(post_13_route, quote=True)
    escaped_post_13_title = html.escape(post_13_title)
    founder_photo_url = html.escape(_static_asset_url("founder-dion.jpg"), quote=True)
    founder_beach_url = html.escape(_static_asset_url("founder-hugo-beach.jpg"), quote=True)
    founder_dion_avatar_url = html.escape(
        _static_asset_url("founder-dion-avatar.jpg"), quote=True
    )
    founder_cmd_fig = _render_product_shot_figure(
        stem="chat",
        figure_label="FIG 01 // COMMAND POST & HTML REPORT CARDS",
        title="WolfeDen Command Post",
        caption="The ADLC command post in practice: unified sidebar with live Den Lead, nested Alpha-to-Beta-to-Pup threads, and theme-aware HTML executive report cards.",
        alt_dark="WolfeDen desktop Command Post in dark theme showing nested Alpha, Beta, and Pup agent threads and a live HTML report card",
        alt_light="WolfeDen desktop Command Post in light theme showing nested Alpha, Beta, and Pup agent threads and a live HTML report card",
        width=2160,
        height=1350,
    )
    if copy is None:
        copy = _load_site_copy(DEFAULT_CONTENT_DIR)["founder"]
    if copy_manifest is None:
        copy_manifest = {}
    # Founder-page copy carries no {{term:...}} tokens, so the term map stays empty.
    stamped = _page_copy_stamper("founder", copy, copy_manifest, term_map={})

    body = f"""
    <section class="founder-hero">
      <div class="container">
        <div class="founder-hero-grid">
          <div class="founder-hero-copy">
            {stamped("span", "hero.eyebrow", attrs='class="eyebrow"')}
            {stamped("h1", "hero.title")}
            {stamped("p", "hero.lead", attrs='class="founder-lead"')}
          </div>
          <figure class="founder-portrait-card">
            <div class="founder-portrait-media" data-hugo-gallery data-active-photo="night">
              <div class="founder-portrait-frame">
                <img class="founder-portrait-img founder-portrait-img--night is-active" data-hugo-photo="night" src="{founder_photo_url}" alt="Hugo — my dog and the muse behind WolfePack, sitting on a lantern-lit cobblestone street at night" width="460" height="460" loading="eager" decoding="async" fetchpriority="high">
                <img class="founder-portrait-img founder-portrait-img--beach" data-hugo-photo="beach" src="{founder_beach_url}" alt="Hugo — my dog and the muse behind WolfePack, smiling in coastal sunlight at a California beach" width="460" height="460" loading="eager" decoding="async">
              </div>
              <div class="founder-photo-switcher" role="group" aria-label="Hugo portrait photos">
                <button type="button" class="founder-photo-tab is-active" data-hugo-photo-btn="night" aria-pressed="true" aria-label="Show Hugo at night on cobblestones">Night</button>
                <button type="button" class="founder-photo-tab" data-hugo-photo-btn="beach" aria-pressed="false" aria-label="Show Hugo in sunlight at the beach">Beach</button>
              </div>
              <div class="founder-paw-wrap">
                <button type="button" class="founder-paw-btn" aria-label="About Hugo" aria-describedby="hugo-tooltip" aria-expanded="false">
                  <svg class="founder-paw-icon" viewBox="0 0 24 24" width="18" height="18" fill="currentColor" aria-hidden="true">
                    <ellipse cx="7" cy="9" rx="2" ry="2.6" transform="rotate(-14 7 9)"/>
                    <ellipse cx="11" cy="6.2" rx="1.9" ry="2.5" transform="rotate(-4 11 6.2)"/>
                    <ellipse cx="15.2" cy="6.9" rx="1.9" ry="2.5" transform="rotate(10 15.2 6.9)"/>
                    <ellipse cx="18.3" cy="10.4" rx="1.8" ry="2.4" transform="rotate(24 18.3 10.4)"/>
                    <path d="M12.4 11.4c-2.6 0-5.4 2.1-5.4 4.7 0 1.8 1.5 2.9 3.1 2.9.9 0 1.6-.4 2.3-.4s1.4.4 2.3.4c1.6 0 3.1-1.1 3.1-2.9 0-2.6-2.8-4.7-5.4-4.7z"/>
                  </svg>
                </button>
                {stamped("div", "hugo.tooltip", attrs='id="hugo-tooltip" class="founder-paw-tooltip" role="tooltip"')}
              </div>
            </div>
            <figcaption class="founder-portrait-caption">
              <img class="founder-dion-avatar" src="{founder_dion_avatar_url}" alt="Dion Hagan" width="48" height="48" loading="eager" decoding="async">
              <div class="founder-portrait-caption-text">
                {stamped("span", "portrait.name", attrs='class="founder-portrait-name"')}
                {stamped("span", "portrait.meta", attrs='class="founder-portrait-meta"')}
              </div>
            </figcaption>
          </figure>
        </div>
        <div class="founder-stats" aria-label="My career at a glance">
          <article class="founder-stat">
            {stamped("span", "stat1.value", attrs='class="founder-stat-value"')}
            {stamped("span", "stat1.label", attrs='class="founder-stat-label"')}
          </article>
          <article class="founder-stat">
            {stamped("span", "stat2.value", attrs='class="founder-stat-value"')}
            {stamped("span", "stat2.label", attrs='class="founder-stat-label"')}
          </article>
          <article class="founder-stat">
            {stamped("span", "stat3.value", attrs='class="founder-stat-value"')}
            {stamped("span", "stat3.label", attrs='class="founder-stat-label"')}
          </article>
          <article class="founder-stat">
            {stamped("span", "stat4.value", attrs='class="founder-stat-value"')}
            {stamped("span", "stat4.label", attrs='class="founder-stat-label"')}
          </article>
        </div>
      </div>
    </section>

    <section class="section founder-inflection-section" aria-labelledby="inflection-heading">
      <div class="container">
        <div class="founder-inflection measure">
          {stamped("p", "inflection.kicker", attrs='class="section-kicker"')}
          {stamped("h2", "inflection.heading", attrs='id="inflection-heading" class="section-title"')}
          {stamped("p", "inflection.para1")}
          {stamped("p", "inflection.para2")}
          {stamped("p", "inflection.para3")}
        </div>
      </div>
    </section>

    <section class="section" aria-labelledby="founder-comparison-heading">
      <div class="container">
        <div class="section-header">
          <div>
            {stamped("p", "comparison.kicker", attrs='class="section-kicker"')}
            {stamped("h2", "comparison.heading", attrs='id="founder-comparison-heading" class="section-title"')}
            {stamped("p", "comparison.lead", attrs='class="section-lead"')}
          </div>
        </div>
        <div class="table-wrap founder-table-wrap">
          <table class="founder-comparison-table">
            <thead>
              <tr>
                <th scope="col">Dimension</th>
                <th scope="col">CI/CD &amp; Spinnaker at Airbnb</th>
                <th scope="col">ADLC &amp; WolfeDen</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <th scope="row">Unit of Work</th>
                <td data-label="CI/CD &amp; Spinnaker at Airbnb">Thousands of Airbnb microservices moving through standardized release pipelines</td>
                <td data-label="ADLC &amp; WolfeDen">Isolated git worktrees and git-native <strong>Beads</strong> task graphs moving through parallel agent shifts</td>
              </tr>
              <tr>
                <th scope="row">Validation Guardrails</th>
                <td data-label="CI/CD &amp; Spinnaker at Airbnb">Automated pre-deploy checks, canary analysis, and rollback gates baked directly into pipelines</td>
                <td data-label="ADLC &amp; WolfeDen">Hermetic unit + E2E test tracks, read-only Reviewer Pups, 2-strike stop-early escalation, and server-side Tier-3 human locks</td>
              </tr>
              <tr>
                <th scope="row">Platform Philosophy</th>
                <td data-label="CI/CD &amp; Spinnaker at Airbnb">Spinnaker as a composable delivery platform &mdash; standardized primitives teams compose safely</td>
                <td data-label="ADLC &amp; WolfeDen">WolfeDen Command Post: <em>&ldquo;we provide the Lego blocks, you build the castle.&rdquo;</em></td>
              </tr>
              <tr>
                <th scope="row">Operator Experience</th>
                <td data-label="CI/CD &amp; Spinnaker at Airbnb">Less deploy babysitting, more production confidence across every release wave</td>
                <td data-label="ADLC &amp; WolfeDen"><strong>Pack Stride</strong>: less chat-tab babysitting, more verified shipping confidence on honest timelines</td>
              </tr>
              <tr>
                <th scope="row">Compute &amp; Ownership</th>
                <td data-label="CI/CD &amp; Spinnaker at Airbnb">Reliable infrastructure freed from ad-hoc brittle scripts</td>
                <td data-label="ADLC &amp; WolfeDen">Hybrid <strong>free local compute</strong> (any VRAM or unified RAM you have) + interchangeable cloud providers &mdash; never chained to one vendor</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="product-shot-founder-wrap">
          {founder_cmd_fig}
        </div>
      </div>
    </section>

    <section class="section" aria-labelledby="creed-heading">
      <div class="container">
        <div class="section-header">
          <div>
            {stamped("p", "creed.kicker", attrs='class="section-kicker"')}
            {stamped("h2", "creed.heading", attrs='id="creed-heading" class="section-title"')}
          </div>
        </div>
        <div class="creed-grid">
          <article class="creed-card">
            {stamped("span", "creed.card1.num", attrs='class="creed-num"')}
            {stamped("h3", "creed.card1.title")}
            {stamped("p", "creed.card1.body")}
          </article>
          <article class="creed-card">
            {stamped("span", "creed.card2.num", attrs='class="creed-num"')}
            {stamped("h3", "creed.card2.title")}
            {stamped("p", "creed.card2.body")}
          </article>
          <article class="creed-card">
            {stamped("span", "creed.card3.num", attrs='class="creed-num"')}
            {stamped("h3", "creed.card3.title")}
            {stamped("p", "creed.card3.body")}
          </article>
        </div>
      </div>
    </section>

    <section class="section" aria-labelledby="further-reading-heading">
      <div class="container">
        <div class="further-reading-card">
          {stamped("h2", "reading.heading", attrs='id="further-reading-heading" class="section-title"')}
          <div class="further-reading-links">
            <a class="reading-link-card" href="https://www.forbes.com/councils/forbestechcouncil/2026/12/10/the-agent-development-lifecycle-is-the-new-cicd/" target="_blank" rel="noopener noreferrer">
              {stamped("strong", "reading.forbes_title")}
              {stamped("span", "reading.forbes_note", attrs='class="reading-link-note"')}
            </a>
            <a class="reading-link-card" href="{escaped_post_13_route}">
              <strong>Story 13 &middot; {escaped_post_13_title}</strong>
              {stamped("span", "reading.story_note", attrs='class="reading-link-note"')}
            </a>
            <a class="reading-link-card is-cta" href="/#early-access">
              {stamped("strong", "reading.cta_title")}
              {stamped("span", "reading.cta_note", attrs='class="reading-link-note"')}
            </a>
          </div>
        </div>
      </div>
    </section>
    """

    return _render_shell(
        title="Dion Hagan — Founder Story: From Airbnb CI/CD & Spinnaker to ADLC & WolfeDen · WolfePack",
        description=(
            "Dion Hagan spent eight years in Airbnb Production Infrastructure (CI/CD, Spinnaker, "
            "and early AI tooling like spinnaker-mcp) before building WolfePack and WolfeDen — a "
            "fast, guardrail-first local agent studio inspired by Hugo."
        ),
        body_html=body,
        active_nav="founder",
        og_image="/assets/blog-13-hero.jpg",
        canonical_path="/founder",
        base_url=base_url,
    )


def _render_charter_page(
    *,
    base_url: str = DEFAULT_SITE_BASE_URL,
    copy: dict[str, dict[str, str]] | None = None,
    copy_manifest: dict[str, Any] | None = None,
) -> str:
    """Render the unlisted `/charter` WIP Cooperative Charter page (noindex, unlinked)."""
    if copy is None:
        copy = _load_site_copy(DEFAULT_CONTENT_DIR)["charter"]
    if copy_manifest is None:
        copy_manifest = {}
    # Charter copy carries no {{term:...}} tokens, so the term map stays empty.
    stamped = _page_copy_stamper("charter", copy, copy_manifest, term_map={})

    body = f"""
    <section class="founder-hero charter-hero">
      <div class="container">
        <div class="charter-wip-banner" role="note" aria-label="Working draft notice">
          {stamped("span", "wip.tag", attrs='class="charter-wip-tag"')}
          {stamped("p", "wip.banner")}
        </div>

        <div class="charter-hero-copy measure">
          {stamped("span", "hero.eyebrow", attrs='class="eyebrow"')}
          {stamped("h1", "hero.title")}
          {stamped("p", "hero.lead", attrs='class="founder-lead"')}
        </div>

        <div class="founder-stats" aria-label="Cooperative charter principles at a glance">
          <article class="founder-stat">
            {stamped("span", "stat1.value", attrs='class="founder-stat-value"')}
            {stamped("span", "stat1.label", attrs='class="founder-stat-label"')}
          </article>
          <article class="founder-stat">
            {stamped("span", "stat2.value", attrs='class="founder-stat-value"')}
            {stamped("span", "stat2.label", attrs='class="founder-stat-label"')}
          </article>
          <article class="founder-stat">
            {stamped("span", "stat3.value", attrs='class="founder-stat-value"')}
            {stamped("span", "stat3.label", attrs='class="founder-stat-label"')}
          </article>
          <article class="founder-stat">
            {stamped("span", "stat4.value", attrs='class="founder-stat-value"')}
            {stamped("span", "stat4.label", attrs='class="founder-stat-label"')}
          </article>
        </div>
      </div>
    </section>

    <section class="section founder-inflection-section" aria-labelledby="charter-preamble-heading">
      <div class="container">
        <div class="founder-inflection measure">
          {stamped("p", "preamble.kicker", attrs='class="section-kicker"')}
          {stamped("h2", "preamble.heading", attrs='id="charter-preamble-heading" class="section-title"')}
          {stamped("p", "preamble.para1")}
          {stamped("p", "preamble.para2")}
          {stamped("blockquote", "preamble.quote", attrs='class="charter-quote"')}
        </div>
      </div>
    </section>

    <section class="section" aria-labelledby="charter-membership-heading">
      <div class="container">
        <div class="section-header">
          <div>
            {stamped("p", "membership.kicker", attrs='class="section-kicker"')}
            {stamped("h2", "membership.heading", attrs='id="charter-membership-heading" class="section-title"')}
            {stamped("p", "membership.lead", attrs='class="section-lead"')}
          </div>
        </div>
        <div class="table-wrap founder-table-wrap">
          <table class="founder-comparison-table">
            <thead>
              <tr>
                <th scope="col">Member Class</th>
                <th scope="col">Who Joins</th>
                <th scope="col">Governance &amp; Voting</th>
                <th scope="col">Economic Share &amp; Patronage</th>
              </tr>
            </thead>
            <tbody>
              <tr>
                <th scope="row">Class A &middot; Worker-Owners</th>
                <td data-label="Who Joins">Core engineers, security stewards, and operators building WolfePack (after a 6&ndash;12 month candidacy)</td>
                <td data-label="Governance &amp; Voting"><strong>1 worker = 1 vote</strong>; holds majority board stewardship (target 65&ndash;75%) to safeguard technical craft and mission</td>
                <td data-label="Economic Share &amp; Patronage">Transparent base pay bounded by a public pay-ratio cap (target &le;2:1) + equal patronage share per full-time hour worked</td>
              </tr>
              <tr>
                <th scope="row">Class B &middot; Builder &amp; Compute Members</th>
                <td data-label="Who Joins">Developers paying Cloud Pup membership dues and/or contributing overnight Mode-1 GPU inference to opt-in OSS</td>
                <td data-label="Governance &amp; Voting"><strong>1 member = 1 vote</strong> in Class B assembly; elects minority board seats (target 25&ndash;35%) and votes on constitutional red lines</td>
                <td data-label="Economic Share &amp; Patronage">Annual Subchapter T patronage rebates proportional to dues paid and verified Night-Shift GPU hours donated (cash credit or burst bonus)</td>
              </tr>
              <tr>
                <th scope="row">Enterprise Sovereign Orgs</th>
                <td data-label="Who Joins">Companies licensing zero-egress internal workstation &amp; GPU pooling under standard B2B contracts</td>
                <td data-label="Governance &amp; Voting">Non-voting commercial counterparties (clean SOC2, SLA, and procurement boundary)</td>
                <td data-label="Economic Share &amp; Patronage">Standard annual licensing; surplus generated flows back into the co-op reserve, worker pool, and developer member rebates</td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <section class="section" aria-labelledby="charter-articles-heading">
      <div class="container">
        <div class="section-header">
          <div>
            {stamped("p", "articles.kicker", attrs='class="section-kicker"')}
            {stamped("h2", "articles.heading", attrs='id="charter-articles-heading" class="section-title"')}
          </div>
        </div>
        <div class="creed-grid charter-articles-grid">
          <article class="creed-card">
            {stamped("span", "articles.article1.num", attrs='class="creed-num"')}
            {stamped("h3", "articles.article1.title")}
            {stamped("p", "articles.article1.body")}
          </article>
          <article class="creed-card">
            {stamped("span", "articles.article2.num", attrs='class="creed-num"')}
            {stamped("h3", "articles.article2.title")}
            {stamped("p", "articles.article2.body")}
          </article>
          <article class="creed-card">
            {stamped("span", "articles.article3.num", attrs='class="creed-num"')}
            {stamped("h3", "articles.article3.title")}
            {stamped("p", "articles.article3.body")}
          </article>
          <article class="creed-card">
            {stamped("span", "articles.article4.num", attrs='class="creed-num"')}
            {stamped("h3", "articles.article4.title")}
            {stamped("p", "articles.article4.body")}
          </article>
          <article class="creed-card">
            {stamped("span", "articles.article5.num", attrs='class="creed-num"')}
            {stamped("h3", "articles.article5.title")}
            {stamped("p", "articles.article5.body")}
          </article>
          <article class="creed-card">
            {stamped("span", "articles.article6.num", attrs='class="creed-num"')}
            {stamped("h3", "articles.article6.title")}
            {stamped("p", "articles.article6.body")}
          </article>
        </div>
      </div>
    </section>

    <section class="section founder-inflection-section" aria-labelledby="charter-surplus-heading">
      <div class="container">
        <div class="section-header">
          <div>
            {stamped("p", "surplus.kicker", attrs='class="section-kicker"')}
            {stamped("h2", "surplus.heading", attrs='id="charter-surplus-heading" class="section-title"')}
            {stamped("p", "surplus.lead", attrs='class="section-lead"')}
          </div>
        </div>
        <div class="creed-grid">
          <article class="creed-card">
            {stamped("span", "surplus.card1.num", attrs='class="creed-num"')}
            {stamped("h3", "surplus.card1.title")}
            {stamped("p", "surplus.card1.body")}
          </article>
          <article class="creed-card">
            {stamped("span", "surplus.card2.num", attrs='class="creed-num"')}
            {stamped("h3", "surplus.card2.title")}
            {stamped("p", "surplus.card2.body")}
          </article>
          <article class="creed-card">
            {stamped("span", "surplus.card3.num", attrs='class="creed-num"')}
            {stamped("h3", "surplus.card3.title")}
            {stamped("p", "surplus.card3.body")}
          </article>
        </div>
      </div>
    </section>

    <section class="section" aria-labelledby="charter-wip-status-heading">
      <div class="container">
        <div class="founder-inflection measure">
          {stamped("p", "wip_status.kicker", attrs='class="section-kicker"')}
          {stamped("h2", "wip_status.heading", attrs='id="charter-wip-status-heading" class="section-title"')}
          {stamped("p", "wip_status.para")}
          <ul class="charter-open-list">
            {stamped("li", "wip_status.item1")}
            {stamped("li", "wip_status.item2")}
            {stamped("li", "wip_status.item3")}
          </ul>
        </div>
      </div>
    </section>

    <section class="section" aria-labelledby="charter-next-heading">
      <div class="container">
        <div class="further-reading-card">
          {stamped("h2", "explore.heading", attrs='id="charter-next-heading" class="section-title"')}
          <div class="further-reading-links">
            <a class="reading-link-card" href="/">
              {stamped("strong", "explore.home_title")}
              {stamped("span", "explore.home_note", attrs='class="reading-link-note"')}
            </a>
            <a class="reading-link-card" href="/founder">
              {stamped("strong", "explore.founder_title")}
              {stamped("span", "explore.founder_note", attrs='class="reading-link-note"')}
            </a>
            <a class="reading-link-card is-cta" href="/#early-access">
              {stamped("strong", "explore.cta_title")}
              {stamped("span", "explore.cta_note", attrs='class="reading-link-note"')}
            </a>
          </div>
        </div>
      </div>
    </section>
    """

    return _render_shell(
        title="Cooperative Charter (Working Draft v0.1) · WolfePack",
        description=(
            "Working draft of the WolfePack Cooperative Charter: a worker- and member-owned "
            "AI compute and engineering cooperative built with local-first software, open books, "
            "and a permanent asset lock."
        ),
        body_html=body,
        active_nav="",
        og_image="/assets/blog-13-hero.jpg",
        canonical_path="/charter",
        base_url=base_url,
        robots_meta="noindex, nofollow",
    )


def _render_manifesto_page(
    *,
    content_dir: pathlib.Path = DEFAULT_CONTENT_DIR,
) -> str:
    """Render the unlisted `/manifesto` plain-human preview draft (noindex, zero nav/footer links)."""
    manifesto_path = pathlib.Path(content_dir) / "manifesto.json"
    data = json.loads(manifesto_path.read_text(encoding="utf-8"))

    esc = lambda value: html.escape(str(value), quote=True)
    esc_text = lambda value: html.escape(str(value))

    meta = data["meta"]
    header = data["header"]
    hero = data["hero"]
    anchor_quote = data["anchor_quote"]
    electricity = data["electricity"]
    commons = data["commons"]
    veto = data["veto"]
    closing = data["closing"]
    footer = data["footer"]

    title = esc_text(meta["title"])
    description = esc(meta["description"])
    styles_href = _static_asset_url("styles.css")
    app_src = _static_asset_url("app.js")

    electricity_cards_html = "\n".join(
        f"""          <article class="manifesto-card">
            <span class="manifesto-card-num">{esc_text(card["num"])}</span>
            <h3 class="manifesto-card-title">{esc_text(card["title"])}</h3>
            <p class="manifesto-card-body">{esc_text(card["body"])}</p>
          </article>"""
        for card in electricity["cards"]
    )

    commons_paras_html = "\n".join(
        f"        <p>{esc_text(p)}</p>" for p in commons["paragraphs"]
    )

    commons_pillars_html = "\n".join(
        f"""          <article class="manifesto-pillar">
            <span class="manifesto-card-num">{esc_text(pillar["num"])}</span>
            <h3 class="manifesto-pillar-title">{esc_text(pillar["title"])}</h3>
            <p class="manifesto-pillar-body">{esc_text(pillar["body"])}</p>
          </article>"""
        for pillar in commons["pillars"]
    )

    veto_paras_html = "\n".join(
        f"        <p>{esc_text(p)}</p>" for p in veto["paragraphs"]
    )

    tweet_data = veto["tweet_exhibit"]
    veto_tweet_html = _render_tweet_exhibit(
        kicker=tweet_data["kicker"],
        author=tweet_data["author"],
        handle=tweet_data["handle"],
        quote_html=f'<blockquote class="tweet-exhibit-quote">{esc_text(tweet_data["quote"])}</blockquote>',
        meta_html=esc_text(tweet_data["meta"]),
        status_label="Subsequently deleted",
        footnote_html=f'<p class="fn-body">{esc_text(tweet_data["footnote"])}</p>',
        fn_num=2,
        fn_id="fn-mgrczyk",
        fnref_id="fnref-mgrczyk",
        indent="        ",
    )

    veto_lines_html = "\n".join(
        f"""          <li class="manifesto-line-item">
            <span class="manifesto-line-dot" aria-hidden="true"></span>
            <div class="manifesto-line-copy">
              <strong>{esc_text(item["label"])}</strong>
              <p>{esc_text(item["body"])}</p>
            </div>
          </li>"""
        for item in veto["lines"]
    )

    closing_paras_html = "\n".join(
        f"        <p>{esc_text(p)}</p>" for p in closing["paragraphs"]
    )

    return f"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>{title}</title>
  <meta name="description" content="{description}">
  <meta name="robots" content="noindex, nofollow">
  <meta property="og:type" content="article">
  <meta property="og:site_name" content="WolfePack">
  <meta property="og:title" content="{esc(meta["title"])}">
  <meta property="og:description" content="{description}">
  <meta name="twitter:card" content="summary">
  <meta name="twitter:title" content="{esc(meta["title"])}">
  <meta name="twitter:description" content="{description}">
  <meta name="theme-color" content="#0b0a09">
  <link rel="icon" type="image/svg+xml" href="/favicon.svg?v=2">
  <link rel="icon" href="/favicon.ico?v=2" sizes="any">
  <link rel="apple-touch-icon" sizes="180x180" href="/apple-touch-icon.png?v=2">
  {_theme_boot_script()}
  <link rel="stylesheet" href="{styles_href}">
</head>
<body class="manifesto-body">
  <a class="skip-link" href="#main-content">Skip to reading</a>
  <header class="manifesto-topbar">
    <div class="manifesto-topbar-inner">
      <span class="manifesto-brand" aria-label="WolfePack">
        <span class="manifesto-brand-mark" aria-hidden="true"><img class="brand-mark-img" src="/favicon.svg" alt="" width="28" height="28" decoding="async"></span>
        <span class="manifesto-brand-name">{esc_text(header["brand_name"])}</span>
      </span>
      <button type="button" class="theme-toggle manifesto-theme-toggle" data-theme-toggle aria-pressed="false" aria-label="Switch to light theme">
        <span data-theme-icon aria-hidden="true">&#9728;</span>
        <span data-theme-label>Light</span>
      </button>
    </div>
  </header>

  <main id="main-content" class="manifesto-main">
    <article class="manifesto-article">
      <section class="manifesto-hero manifesto-measure">
        <p class="manifesto-kicker">{esc_text(hero["kicker"])}</p>
        <h1 class="manifesto-h1">{esc_text(hero["headline"])}</h1>
        <p class="manifesto-deck">{esc_text(hero["deck"])}</p>
        <p class="manifesto-reading-note">{esc_text(hero["reading_note"])}</p>
      </section>

      <section class="manifesto-section manifesto-measure" aria-label="Core conviction">
        <blockquote class="manifesto-pullquote">
          <p>{esc_text(anchor_quote["text"])}</p>
        </blockquote>
      </section>

      <section class="manifesto-section manifesto-measure" aria-labelledby="section-electricity">
        <p class="manifesto-section-kicker">{esc_text(electricity["kicker"])}</p>
        <h2 id="section-electricity" class="manifesto-h2">{esc_text(electricity["heading"])}</h2>
        <blockquote class="manifesto-featured-quote">
          <p>{esc_text(electricity["quote"])}</p>
        </blockquote>
        <p class="manifesto-prose-lead">{esc_text(electricity["lead"])}</p>
        <div class="manifesto-card-stack">
{electricity_cards_html}
        </div>
      </section>

      <hr class="manifesto-rule manifesto-measure" aria-hidden="true">

      <section class="manifesto-section" aria-labelledby="section-commons">
        <div class="manifesto-measure">
          <p class="manifesto-section-kicker">{esc_text(commons["kicker"])}</p>
          <h2 id="section-commons" class="manifesto-h2">{esc_text(commons["heading"])}<sup class="fn-ref"><a href="#fn-zero-degrees" id="fnref-zero-degrees" aria-label="Footnote 1: Zero Degrees and the +3°C climate threshold">1</a></sup></h2>
          <div class="manifesto-prose">
{commons_paras_html}
          </div>
        </div>
        <div class="manifesto-pillar-wrap">
          <div class="manifesto-pillar-grid">
{commons_pillars_html}
          </div>
        </div>
        <div class="manifesto-measure">
          <blockquote class="manifesto-pullquote manifesto-pullquote-closer">
            <p>{esc_text(commons["closer"])}</p>
          </blockquote>
          <aside id="fn-zero-degrees" class="section-footnote" aria-label="Footnote 1">
            <span class="fn-num" aria-hidden="true">1</span>
            <p class="fn-body">{esc_text(commons["footnote"])}</p>
            <a class="fn-back" href="#fnref-zero-degrees" aria-label="Back to heading">↩</a>
          </aside>
        </div>
      </section>

      <hr class="manifesto-rule manifesto-measure" aria-hidden="true">

      <section class="manifesto-section manifesto-measure" aria-labelledby="section-veto">
        <p class="manifesto-section-kicker">{esc_text(veto["kicker"])}</p>
        <h2 id="section-veto" class="manifesto-h2">{esc_text(veto["heading"])}</h2>
        <div class="manifesto-prose">
{veto_paras_html}
        </div>
{veto_tweet_html}
        <ul class="manifesto-lines" role="list">
{veto_lines_html}
        </ul>
      </section>

      <section class="manifesto-section manifesto-measure" aria-labelledby="section-closing">
        <div class="manifesto-closing-card">
          <p class="manifesto-section-kicker">{esc_text(closing["kicker"])}</p>
          <h2 id="section-closing" class="manifesto-h2 manifesto-closing-h2">{esc_text(closing["heading"])}</h2>
          <div class="manifesto-prose">
{closing_paras_html}
          </div>
          <p class="manifesto-signoff">{esc_text(closing["signoff"])}</p>
        </div>
      </section>
    </article>
  </main>

  <footer class="manifesto-footer">
    <div class="manifesto-footer-inner manifesto-measure">
      <p class="manifesto-footer-label">{esc_text(footer["label"])}</p>
      <p class="manifesto-footer-note">{esc_text(footer["note"])}</p>
    </div>
  </footer>
  <script src="{app_src}" defer></script>
</body>
</html>
"""


def _blog_post_newest_first_key(post: BlogPost) -> tuple[str, int, str]:
    num_str = str(post.number or "").strip()
    num_val = int(num_str) if num_str.isdigit() else -1
    return (post.published_date or "0000-00-00", num_val, num_str)


def _sort_blog_posts_newest_first(posts: Sequence[BlogPost]) -> list[BlogPost]:
    return sorted(posts, key=_blog_post_newest_first_key, reverse=True)


def _render_blog_index(
    posts: list[BlogPost], *, base_url: str = DEFAULT_SITE_BASE_URL
) -> str:
    grouped_sections: dict[str, list[BlogPost]] = {}
    for post in posts:
        grouped_sections.setdefault(post.section, []).append(post)

    ordered_sections: list[tuple[str, list[BlogPost]]] = sorted(
        (
            (sec_name, _sort_blog_posts_newest_first(sec_posts))
            for sec_name, sec_posts in grouped_sections.items()
        ),
        key=lambda item: max(_blog_post_newest_first_key(p) for p in item[1]),
        reverse=True,
    )

    filter_groups: list[tuple[str, str, int]] = [("all", "All Stories", len(posts))]
    for sec_name, sec_posts in ordered_sections:
        filter_groups.append((slugify(sec_name), sec_name, len(sec_posts)))

    section_blocks: list[str] = []
    for sec_name, sec_posts in ordered_sections:
        sec_key = slugify(sec_name)
        cards = "\n".join(
            f"""<article class="story-card" data-filter-item="{html.escape(sec_key, quote=True)}">
              <a class="story-thumb" href="{html.escape(p.route, quote=True)}" tabindex="-1" aria-hidden="true">
                <img src="{html.escape(p.hero_image or '/assets/blog-index-hero.jpg', quote=True)}" alt="{html.escape(p.title, quote=True)}" loading="lazy" decoding="async">
              </a>
              <div class="story-body">
                <div class="story-meta">
                  <span class="story-cat">{html.escape(p.number)} · {html.escape(p.category)}</span>
                  <span>{html.escape(p.reading_time)}</span>
                </div>
                <h3><a href="{html.escape(p.route, quote=True)}">{html.escape(p.title)}</a></h3>
                <p class="story-summary">{html.escape(p.summary)}</p>
                <div class="story-footer-row">
                  <time class="story-date" datetime="{html.escape(p.published_date, quote=True)}">{html.escape(p.published_label)}</time>
                  <a class="story-cta" href="{html.escape(p.route, quote=True)}">Read story &rarr;</a>
                </div>
              </div>
            </article>"""
            for p in sec_posts
        )
        section_blocks.append(
            f"""<section class="section" data-filter-section="{html.escape(sec_key, quote=True)}">
              <div class="container">
                <p class="section-kicker">Engineering Journal</p>
                <h2 class="section-title mb-lg">{html.escape(sec_name)}</h2>
                <div class="cards-grid">{cards}</div>
              </div>
            </section>"""
        )

    search_widget = _render_search_widget(
        scope="blog",
        placeholder=f"Search all {len(posts)} stories & 9 architecture docs (e.g. RTX 5090, Beads, 70ms, Council)...",
        filter_groups=filter_groups,
    )

    body = f"""
    <section class="page-banner">
      <div class="container">
        <div class="banner-top-row">
          <div class="breadcrumb"><a href="/">Home</a><span>/</span><span>Engineering Blog</span></div>
          <a class="btn btn-secondary btn-sm rss-btn" href="/blog/feed.xml">RSS Feed</a>
        </div>
        <p class="section-kicker">WolfePack Engineering Blog</p>
        <h1 class="section-title">Real Stories From Building an Autonomous Multi-Agent Studio</h1>
        <p class="section-lead">
          {len(posts)} illustrated field reports with verified telemetry, honest retros, and architecture diagrams.
        </p>
        {search_widget}
      </div>
    </section>
    <div data-catalog-container>
      {''.join(section_blocks)}
    </div>
    """

    return _render_shell(
        title="Engineering Blog — WolfePack",
        description="Verified engineering stories, benchmarks, and architectural deep dives from building WolfePack & WolfeDen.",
        body_html=body,
        active_nav="blog",
        og_image="/assets/blog-index-hero.jpg",
        canonical_path="/blog",
        base_url=base_url,
    )


# Founder Mode Phase 3 (wp-643.41): Markdown quick-edit sources. Every rendered
# /blog/<slug>, /docs/<slug> and /docs/concepts/<slug> page stamps its article
# container with data-md-source / data-md-file, and copy-manifest.json gains a
# sorted "markdown" allow-list mapping each key to its repo-relative .md source
# for Phase 3 server-side reading & publishing (site/copy_editor.py).
def _md_key_file_for_post(post: BlogPost) -> tuple[str, str]:
    return f"blog.{post.slug}", f"docs/wiki/{post.source_file}"


def _md_key_file_for_doc(doc: DocPage) -> tuple[str, str]:
    return f"docs.{doc.slug}", f"docs/wiki/{doc.source_file}"


def _md_key_file_for_concept(concept: ConceptPage) -> tuple[str, str]:
    return f"concepts.{concept.slug}", f"site/concepts/{concept.source_file}"


def _md_stamp(md_key: str, md_file: str) -> str:
    """data-md-source / data-md-file attributes for an article container."""
    return (
        f' data-md-source="{html.escape(md_key, quote=True)}"'
        f' data-md-file="{html.escape(md_file, quote=True)}"'
    )


def _render_blog_post(
    post: BlogPost,
    md_text: str,
    route_map: dict[str, str],
    prev_post: BlogPost | None,
    next_post: BlogPost | None,
    *,
    base_url: str = DEFAULT_SITE_BASE_URL,
) -> tuple[str, list[dict[str, Any]]]:
    rendered_html, toc_items = render_markdown_with_toc(
        md_text,
        route_map,
        skip_first_h1=True,
        strip_leading_byline=True,
    )
    toc_html = _render_toc_panel(toc_items, label="On This Page")
    md_key, md_file = _md_key_file_for_post(post)

    nav_parts: list[str] = []
    if prev_post:
        nav_parts.append(
            f'<a class="article-nav-link" href="{html.escape(prev_post.route, quote=True)}">'
            f'<span class="article-nav-dir">&larr; Previous Story</span>'
            f'<strong>{html.escape(prev_post.number)} · {html.escape(prev_post.title)}</strong></a>'
        )
    else:
        nav_parts.append(
            '<a class="article-nav-link" href="/blog">'
            '<span class="article-nav-dir">&larr; All Stories</span>'
            "<strong>Back to Engineering Blog Index</strong></a>"
        )
    if next_post:
        nav_parts.append(
            f'<a class="article-nav-link" href="{html.escape(next_post.route, quote=True)}">'
            f'<span class="article-nav-dir">Next Story &rarr;</span>'
            f'<strong>{html.escape(next_post.number)} · {html.escape(next_post.title)}</strong></a>'
        )
    else:
        nav_parts.append(
            '<a class="article-nav-link" href="/docs">'
            '<span class="article-nav-dir">Continue Reading &rarr;</span>'
            "<strong>Explore Architecture Docs &amp; Field Guide</strong></a>"
        )

    body = f"""
    <section class="page-banner">
      <div class="container">
        <div class="breadcrumb">
          <a href="/">Home</a><span>/</span>
          <a href="/blog">Engineering Blog</a><span>/</span>
          <span>Story {html.escape(post.number)}</span>
        </div>
        <div class="article-meta-bar" aria-label="Story metadata">
          <span class="meta-pill meta-pill-series">{html.escape(post.section)}</span>
          <span class="meta-pill">Story {html.escape(post.number)} · {html.escape(post.category)}</span>
          <span class="meta-pill meta-pill-time">{html.escape(post.reading_time)}</span>
          <time class="meta-pill meta-pill-date" datetime="{html.escape(post.published_date, quote=True)}">{html.escape(post.published_label)}</time>
          <span class="meta-pill meta-pill-author">By {html.escape(post.author)}</span>
        </div>
        <h1 class="section-title">{html.escape(post.title)}</h1>
        <p class="section-lead">{html.escape(post.summary)}</p>
      </div>
    </section>
    <div class="article-shell">
      <div class="container article-layout">
        <article class="article-main"{_md_stamp(md_key, md_file)}>
          <div class="prose">
            {rendered_html}
          </div>
          <nav class="article-nav" aria-label="Story navigation">
            {''.join(nav_parts)}
          </nav>
        </article>
        {toc_html}
      </div>
    </div>
    """

    page_html = _render_shell(
        title=f"{post.title} — WolfePack Engineering Blog",
        description=post.summary,
        body_html=body,
        active_nav="blog",
        og_image=post.hero_image or "/assets/blog-index-hero.jpg",
        canonical_path=post.route,
        base_url=base_url,
        og_type="article",
        published_date=post.published_date,
        article_section=post.category,
    )
    return page_html, toc_items


def _render_docs_index(
    docs: list[DocPage], *, base_url: str = DEFAULT_SITE_BASE_URL
) -> str:
    groups: dict[str, list[DocPage]] = {}
    for d in docs:
        groups.setdefault(d.group, []).append(d)

    filter_groups: list[tuple[str, str, int]] = [("all", "All Guides", len(docs))]
    for grp_name, grp_docs in groups.items():
        filter_groups.append((slugify(grp_name), grp_name, len(grp_docs)))

    sections: list[str] = []
    for grp_name, grp_docs in groups.items():
        grp_key = slugify(grp_name)
        cards = "\n".join(
            f"""<a class="doc-card" href="{html.escape(d.route, quote=True)}" data-filter-item="{html.escape(grp_key, quote=True)}">
              <div class="doc-card-meta">
                <span class="doc-group">{html.escape(d.group)}</span>
                <span class="doc-read-time">{html.escape(d.reading_time)}</span>
              </div>
              <h3>{html.escape(d.title)}</h3>
              <p>{html.escape(d.summary)}</p>
            </a>"""
            for d in grp_docs
        )
        sections.append(
            f"""<section class="section" data-filter-section="{html.escape(grp_key, quote=True)}">
              <div class="container">
                <p class="section-kicker">Architecture &amp; Field Guide</p>
                <h2 class="section-title mb-md">{html.escape(grp_name)}</h2>
                <div class="docs-grid">{cards}</div>
              </div>
            </section>"""
        )

    search_widget = _render_search_widget(
        scope="docs",
        placeholder="Search concepts, architecture docs & blog stories (e.g. KV Thrash, Pulse, #bridge, Council)...",
        filter_groups=filter_groups,
    )
    docs_fleet_fig = _render_product_shot_figure(
        stem="fleet",
        figure_label="FIG 05 // LIVE QUOTAS & FREE LOCAL GPU SAVINGS",
        title="Pack Usage, Live Quotas & Free Local GPU Savings",
        caption="The operational command post documented below: live multi-provider quota pacing paired with free local GPU run savings.",
        alt_dark="WolfeDen desktop Pack Usage view in dark theme showing live multi-provider quotas and free local GPU savings",
        alt_light="WolfeDen desktop Pack Usage view in light theme showing live multi-provider quotas and free local GPU savings",
        width=2160,
        height=1350,
        extra_class="product-shot-figure--compact",
    )

    body = f"""
    <section class="page-banner">
      <div class="container">
        <div class="breadcrumb"><a href="/">Home</a><span>/</span><span>Docs</span></div>
        <p class="section-kicker">WolfePack Field Guide &amp; Architecture</p>
        <h1 class="section-title">From Single Chat Box to Autonomous Engineering Company</h1>
        <p class="section-lead">
          {len(docs)} guides covering the Pack Model, isolated Project Packs, free local GPU arbitrage,
          3-Tier governance, and full harness internals.
        </p>
        {search_widget}
      </div>
    </section>
    <section class="product-shot-inline-band" aria-label="WolfeDen Pack Usage preview">
      <div class="container">
        {docs_fleet_fig}
      </div>
    </section>
    <div data-catalog-container>
      <section class="concepts-hub-callout" aria-labelledby="concepts-callout-heading">
        <div class="container">
          <div class="concepts-callout-panel">
            <div>
              <p class="section-kicker">New &middot; Visual Conceptual Guides</p>
              <h2 id="concepts-callout-heading" class="section-title">Concepts Hub: 20 Plain-English Deep Dives &amp; 6 Interactive Simulators</h2>
              <p class="section-lead">
                Learn Pack Hierarchy, Workspaces, Observability &amp; Cadence, Companion Guardrails, and Foundations &amp; Sovereignty with zero prerequisite jargon&mdash;complete with live KV Thrash, Pulse, Bead DAG, Fleet Runway, and Permission simulators.
              </p>
            </div>
            <a class="btn btn-primary" href="/docs/concepts">Explore Concepts Hub &rarr;</a>
          </div>
        </div>
      </section>
      {''.join(sections)}
    </div>
    """

    return _render_shell(
        title="Architecture Docs — WolfePack",
        description="Plain-English field guides and deep harness architecture documentation for WolfePack & WolfeDen.",
        body_html=body,
        active_nav="docs",
        og_image="/assets/blog-index-hero.jpg",
        canonical_path="/docs",
        base_url=base_url,
    )


def _render_doc_page(
    doc: DocPage,
    all_docs: list[DocPage],
    md_text: str,
    route_map: dict[str, str],
    *,
    base_url: str = DEFAULT_SITE_BASE_URL,
    post_count: int | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    rendered_html, toc_items = render_markdown_with_toc(
        md_text, route_map, skip_first_h1=True
    )
    toc_html = _render_toc_panel(toc_items, label="On This Page")
    md_key, md_file = _md_key_file_for_doc(doc)

    sidebar_items = "\n".join(
        f'<li><a href="{html.escape(d.route, quote=True)}"'
        f'{" aria-current=\"page\"" if d.slug == doc.slug else ""}>'
        f"{html.escape(d.title)}</a></li>"
        for d in all_docs
    )

    idx = next((k for k, d in enumerate(all_docs) if d.slug == doc.slug), 0)
    prev_doc = all_docs[idx - 1] if idx > 0 else None
    next_doc = all_docs[idx + 1] if idx + 1 < len(all_docs) else None

    nav_parts: list[str] = []
    if prev_doc:
        nav_parts.append(
            f'<a class="article-nav-link" href="{html.escape(prev_doc.route, quote=True)}">'
            f'<span class="article-nav-dir">&larr; Previous Guide</span>'
            f'<strong>{html.escape(prev_doc.title)}</strong></a>'
        )
    else:
        nav_parts.append(
            '<a class="article-nav-link" href="/docs">'
            '<span class="article-nav-dir">&larr; All Guides</span>'
            "<strong>Back to Architecture Docs Index</strong></a>"
        )
    if next_doc:
        nav_parts.append(
            f'<a class="article-nav-link" href="{html.escape(next_doc.route, quote=True)}">'
            f'<span class="article-nav-dir">Next Guide &rarr;</span>'
            f'<strong>{html.escape(next_doc.title)}</strong></a>'
        )
    else:
        blog_cta = (
            f"Read the {post_count} Engineering Blog Stories"
            if post_count
            else "Read the Engineering Blog Stories"
        )
        nav_parts.append(
            '<a class="article-nav-link" href="/blog">'
            '<span class="article-nav-dir">Next Destination &rarr;</span>'
            f"<strong>{blog_cta}</strong></a>"
        )

    body = f"""
    <section class="page-banner">
      <div class="container">
        <div class="breadcrumb">
          <a href="/">Home</a><span>/</span>
          <a href="/docs">Docs</a><span>/</span>
          <span>{html.escape(doc.title)}</span>
        </div>
        <div class="article-meta-bar" aria-label="Documentation metadata">
          <span class="meta-pill meta-pill-series">{html.escape(doc.group)}</span>
          <span class="meta-pill">Guide {doc.order} of {len(all_docs)}</span>
          <span class="meta-pill meta-pill-time">{html.escape(doc.reading_time)}</span>
        </div>
        <h1 class="section-title">{html.escape(doc.title)}</h1>
      </div>
    </section>
    <div class="article-shell">
      <div class="container doc-layout">
        <aside class="doc-sidebar" aria-label="Documentation chapters">
          <a class="sidebar-hub-link" href="/docs/concepts">Concepts Hub (20 Guides) &rarr;</a>
          <details class="doc-chapters-details" data-doc-chapters open>
            <summary class="toc-summary">
              <span>Field Guide &amp; Internals</span>
              <span class="toc-chevron" aria-hidden="true">&#9662;</span>
            </summary>
            <ul>{sidebar_items}</ul>
          </details>
        </aside>
        <article class="doc-main"{_md_stamp(md_key, md_file)}>
          <div class="prose">
            {rendered_html}
          </div>
          <nav class="article-nav" aria-label="Documentation navigation">
            {''.join(nav_parts)}
          </nav>
        </article>
        {toc_html}
      </div>
    </div>
    """

    page_html = _render_shell(
        title=f"{doc.title} — WolfePack Docs",
        description=doc.summary or f"{doc.title} — WolfePack documentation.",
        body_html=body,
        active_nav="docs",
        og_image="/assets/blog-index-hero.jpg",
        canonical_path=doc.route,
        base_url=base_url,
    )
    return page_html, toc_items


def _render_concepts_index(
    groups: list[ConceptGroup],
    concepts: list[ConceptPage],
    *,
    base_url: str = DEFAULT_SITE_BASE_URL,
) -> str:
    concepts_by_group: dict[str, list[ConceptPage]] = {}
    for c in concepts:
        concepts_by_group.setdefault(c.group_key, []).append(c)

    filter_groups: list[tuple[str, str, int]] = [("all", "All Concepts", len(concepts))]
    for grp in groups:
        grp_items = concepts_by_group.get(grp.key, [])
        filter_groups.append((grp.key, grp.title, len(grp_items)))

    interactive_count = sum(1 for c in concepts if c.visual_kind == "interactive")

    section_blocks: list[str] = []
    for grp_idx, grp in enumerate(groups, 1):
        grp_items = concepts_by_group.get(grp.key, [])
        cards = "\n".join(
            f"""<a class="concept-card" href="{html.escape(c.route, quote=True)}" data-filter-item="{html.escape(grp.key, quote=True)}">
              <div class="concept-card-meta">
                <span class="concept-num">{c.order:02d} &middot; {html.escape(c.group)}</span>
                <span class="concept-visual-pill{' is-interactive' if c.visual_kind == 'interactive' else ''}">{html.escape('Interactive Simulator' if c.visual_kind == 'interactive' else 'Editorial Diagram')}</span>
              </div>
              <h3>{html.escape(c.title)}</h3>
              <p>{html.escape(c.summary)}</p>
              <div class="concept-card-footer">
                <span>{html.escape(c.visual_label)}</span>
                <span class="concept-read-time">{html.escape(c.reading_time)} &rarr;</span>
              </div>
            </a>"""
            for c in grp_items
        )
        section_blocks.append(
            f"""<section id="{html.escape(grp.key, quote=True)}" class="section concept-group-section" data-filter-section="{html.escape(grp.key, quote=True)}">
              <div class="container">
                <p class="section-kicker">0{grp_idx} &middot; {html.escape(grp.kicker)}</p>
                <h2 class="section-title">{html.escape(grp.title)}</h2>
                <p class="section-lead mb-md">{html.escape(grp.description)}</p>
                <div class="concepts-grid">{cards}</div>
              </div>
            </section>"""
        )

    unique_sim_count = len({c.visual_id for c in concepts if c.visual_kind == "interactive"})
    search_widget = _render_search_widget(
        scope="concept",
        placeholder=f"Search all {len(concepts)} concepts, docs & stories (e.g. KV Thrash, Pulse, Den Lead, Bead DAG, Tier 3)...",
        filter_groups=filter_groups,
    )
    concepts_tasks_fig = _render_product_shot_figure(
        stem="tasks",
        figure_label="FIG 04 // TASKS & BEADS COCKPIT",
        title="Initiatives, Beads DAGs & Multi-Agent Worktrees in Action",
        caption="Live desktop view of the Tasks and Beads Cockpit coordinating active Initiatives, dependencies, and parallel worktrees.",
        alt_dark="WolfeDen desktop Tasks and Beads Cockpit in dark theme illustrating Initiatives, Beads DAGs, and multi-agent worktrees",
        alt_light="WolfeDen desktop Tasks and Beads Cockpit in light theme illustrating Initiatives, Beads DAGs, and multi-agent worktrees",
        width=2160,
        height=1350,
        extra_class="product-shot-figure--compact",
    )

    body = f"""
    <section class="page-banner">
      <div class="container">
        <div class="breadcrumb">
          <a href="/">Home</a><span>/</span>
          <a href="/docs">Docs</a><span>/</span>
          <span>Concepts</span>
        </div>
        <p class="section-kicker">WolfePack Conceptual Documentation</p>
        <h1 class="section-title">Concepts: Every Mental Model in Plain English</h1>
        <p class="section-lead">
          {len(concepts)} crisp guides grouped across Pack Hierarchy, Workspaces, Observability &amp; Cadence,
          Companion Core Concepts, and Foundations &amp; Sovereignty &mdash; featuring {unique_sim_count} interactive zero-CDN simulators ({interactive_count} interactive pages)
          and bespoke editorial diagrams so anyone can master WolfePack without prior jargon.
        </p>
        <div class="concepts-orientation-strip" aria-label="Recommended reading paths">
          <a class="orientation-chip" href="/docs/concepts/den-lead">Start with Hierarchy: Den Lead &rarr; Pup</a>
          <a class="orientation-chip" href="/docs/concepts/performance">Try KV Thrash Simulator &rarr;</a>
          <a class="orientation-chip" href="/docs/concepts/pulse">Try Pulse Window Scrubber &rarr;</a>
          <a class="orientation-chip" href="/docs/concepts/permissions-guardrails">Try 3-Tier Permission Router &rarr;</a>
        </div>
        {search_widget}
      </div>
    </section>
    <section class="product-shot-inline-band" aria-label="WolfeDen Tasks and Beads Cockpit preview">
      <div class="container">
        {concepts_tasks_fig}
      </div>
    </section>
    <div data-catalog-container>
      {''.join(section_blocks)}
    </div>
    """

    return _render_shell(
        title="Concepts — WolfePack Docs",
        description=(
            "Twenty plain-English conceptual guides and six interactive zero-CDN simulators covering "
            "Pack Hierarchy, WolfeDen Workspaces, Performance, Simulations, Pulse, Pack Sprint, Guardrails, "
            "and Foundations & Sovereignty."
        ),
        body_html=body,
        active_nav="concepts",
        og_image="/assets/blog-index-hero.jpg",
        canonical_path="/docs/concepts",
        base_url=base_url,
    )


def _svg_decentralized_federation() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 330" role="img" aria-label="Decentralized federation pooling idle consumer GPUs, Macs, and laptops with solar power and compute credits into a peer network">
  <title>Decentralized Federation: Idle Silicon to Populist Data Center</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="328" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">DECENTRALIZED FEDERATION · AVAILABLE TODAY VS. NORTH-STAR ROADMAP</text>

  <!-- Left zone: Today (Your Desk + Private LAN) -->
  <rect class="csvg-zone-sage" x="32" y="54" width="290" height="210" rx="14"/>
  <text class="csvg-tag-sage" x="50" y="78">AVAILABLE TODAY · SHIPPED</text>
  <text class="csvg-label" x="50" y="102">Your Desk &amp; Private LAN</text>

  <rect class="csvg-card-sage" x="50" y="118" width="254" height="58" rx="10"/>
  <text class="csvg-label" x="66" y="142">Desktop GPU / Laptop / Mac</text>
  <text class="csvg-muted" x="66" y="160">Free local inference · private files</text>

  <rect class="csvg-card" x="50" y="190" width="254" height="58" rx="10"/>
  <text class="csvg-label" x="66" y="214">PackWire LAN Routing</text>
  <text class="csvg-muted" x="66" y="232">Share jobs between your own boxes</text>

  <!-- Arrows Today -> Next -->
  <line class="csvg-line-sage" x1="322" y1="158" x2="366" y2="158"/>
  <circle class="csvg-dot-sage" cx="344" cy="158" r="5"/>

  <!-- Center zone: Opt-in Peer Pool (Building Next) -->
  <rect class="csvg-card-accent" x="366" y="54" width="246" height="210" rx="14"/>
  <text class="csvg-tag-accent" x="384" y="78">BUILDING NEXT · OPT-IN</text>
  <text class="csvg-label" x="384" y="102">Encrypted Peer Mesh</text>
  <text class="csvg-muted" x="384" y="128">Idle 18+ hrs/day hardware</text>
  <text class="csvg-muted" x="384" y="146">contributes spare cycles:</text>

  <rect class="csvg-strip" x="384" y="162" width="210" height="36" rx="8"/>
  <text class="csvg-mono" x="489" y="185" text-anchor="middle">E2E Encrypted Task Packets</text>

  <rect class="csvg-strip" x="384" y="208" width="210" height="36" rx="8"/>
  <text class="csvg-mono" x="489" y="231" text-anchor="middle">Verifiable Worker Proofs</text>

  <!-- Arrows Mesh -> Outcome -->
  <line class="csvg-line-accent" x1="612" y1="122" x2="650" y2="122"/>
  <line class="csvg-line-teal" x1="612" y1="202" x2="650" y2="202"/>

  <!-- Right zone: Outcomes -->
  <rect class="csvg-card-teal" x="650" y="54" width="198" height="98" rx="12"/>
  <text class="csvg-tag-teal" x="668" y="78">CLEAN FOOTPRINT</text>
  <text class="csvg-label" x="668" y="102">Existing Power</text>
  <text class="csvg-muted" x="668" y="122">Home solar &amp; batteries;</text>
  <text class="csvg-muted" x="668" y="138">no new water-guzzling halls</text>

  <rect class="csvg-card" x="650" y="166" width="198" height="98" rx="12"/>
  <text class="csvg-tag-accent" x="668" y="190">PEOPLE-OWNED</text>
  <text class="csvg-label" x="668" y="214">Compute Credits</text>
  <text class="csvg-muted" x="668" y="234">Earn credits sharing idle</text>
  <text class="csvg-muted" x="668" y="250">iron; spend on bursts</text>

  <!-- Footer -->
  <rect class="csvg-strip" x="32" y="280" width="816" height="30" rx="8"/>
  <text class="csvg-mono" x="440" y="299" text-anchor="middle">Today: Local + private LAN PackWire · Roadmap: opt-in peer federation (not live yet)</text>
</svg>"""
    return (
        svg,
        "Your own desk and private LAN PackWire work today; opt-in encrypted peer federation with compute credits is the open north-star roadmap.",
    )


def _svg_local_silicon_open_weight() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 326" role="img" aria-label="Open-weight model files downloaded onto your own laptop, Mac unified memory, or desktop GPU running privately offline with zero API fees">
  <title>Local Silicon and Open-Weight Models Under Your Own Roof</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="324" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">LOCAL SILICON &amp; OPEN-WEIGHT MODELS · RUN ON WHAT YOU ALREADY OWN</text>

  <!-- Left: Open-weight files -->
  <rect class="csvg-card-accent" x="32" y="64" width="224" height="192" rx="14"/>
  <text class="csvg-tag-accent" x="50" y="90">OPEN-WEIGHT FILES</text>
  <text class="csvg-label" x="50" y="114">Download Once, Keep</text>
  <text class="csvg-muted" x="50" y="140">• Inspectable model weights</text>
  <text class="csvg-muted" x="50" y="160">• Swappable model families</text>
  <text class="csvg-muted" x="50" y="180">• No per-token API meter</text>
  <text class="csvg-muted" x="50" y="200">• Works completely offline</text>
  <text class="csvg-mono" x="50" y="232">Qwen4 / Llama / Mistral</text>

  <!-- Arrows -->
  <line class="csvg-line-accent" x1="256" y1="160" x2="310" y2="100"/>
  <line class="csvg-line-accent" x1="256" y1="160" x2="310" y2="160"/>
  <line class="csvg-line-accent" x1="256" y1="160" x2="310" y2="220"/>

  <!-- Middle: Any Hardware Tiers -->
  <rect class="csvg-card-sage" x="310" y="66" width="268" height="58" rx="10"/>
  <text class="csvg-tag-sage" x="328" y="89">LAPTOP / ENTRY RIG</text>
  <text class="csvg-muted" x="328" y="109">Drafting, summaries &amp; quick edits</text>

  <rect class="csvg-card-sage" x="310" y="131" width="268" height="58" rx="10"/>
  <text class="csvg-tag-sage" x="328" y="154">APPLE SILICON UNIFIED RAM</text>
  <text class="csvg-muted" x="328" y="174">Quiet local coding &amp; large context</text>

  <rect class="csvg-card-sage" x="310" y="196" width="268" height="58" rx="10"/>
  <text class="csvg-tag-sage" x="328" y="219">DESKTOP GPU (VRAM)</text>
  <text class="csvg-muted" x="328" y="239">High-speed parallel Pups (2B / 2R)</text>

  <!-- Arrows to Guarantees -->
  <line class="csvg-line-sage" x1="578" y1="160" x2="626" y2="160"/>

  <!-- Right: Ownership guarantees -->
  <rect class="csvg-card-teal" x="626" y="64" width="222" height="192" rx="14"/>
  <text class="csvg-tag-teal" x="644" y="90">WHAT YOU GAIN</text>
  <text class="csvg-label" x="644" y="114">Everyday Autonomy</text>
  <text class="csvg-muted" x="644" y="142">• Zero API fees per task</text>
  <text class="csvg-muted" x="644" y="164">• Files stay on your disk</text>
  <text class="csvg-muted" x="644" y="186">• No surprise rate limits</text>
  <text class="csvg-muted" x="644" y="208">• Power cost is honest,</text>
  <text class="csvg-muted" x="644" y="224">  rent-free &amp; predictable</text>

  <!-- Footer -->
  <rect class="csvg-strip" x="32" y="276" width="816" height="30" rx="8"/>
  <text class="csvg-mono" x="440" y="295" text-anchor="middle">Whaddya got? Start on the VRAM or unified RAM you already own — swap bigger silicon anytime.</text>
</svg>"""
    return (
        svg,
        "Open-weight model files run privately on whatever laptop, unified-RAM Mac, or desktop GPU you already own—no per-token cloud meter.",
    )


def _svg_frontier_cloud_tokens() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 326" role="img" aria-label="Token metering split comparing everyday local silicon work against frontier cloud bursts for hard reasoning">
  <title>Frontier Cloud Tokens: Rent the Grid Only for Hard Surges</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="324" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">FRONTIER CLOUD &amp; TOKENS · USE THE GRID FOR SURGES, NOT CHORES</text>

  <!-- Top meter bar -->
  <rect class="csvg-strip" x="32" y="54" width="816" height="34" rx="8"/>
  <rect class="csvg-fill-sage" x="34" y="56" width="626" height="30" rx="6"/>
  <rect class="csvg-fill-accent" x="664" y="56" width="182" height="30" rx="6"/>
  <text class="csvg-bar-ink" x="347" y="76" text-anchor="middle">~80% ROUTINE WORK · FREE LOCAL SILICON (ZERO API FEES)</text>
  <text class="csvg-bar-ink" x="755" y="76" text-anchor="middle">~20% SURGES · CLOUD</text>

  <!-- Left: Token metering explanation -->
  <rect class="csvg-card-rose" x="32" y="114" width="256" height="146" rx="12"/>
  <text class="csvg-tag-rose" x="50" y="138">THE TOKEN METER</text>
  <text class="csvg-label" x="50" y="162">Words Billed Piece by Piece</text>
  <text class="csvg-muted" x="50" y="186">Every prompt, file dump, retry,</text>
  <text class="csvg-muted" x="50" y="204">and reply burns input + output</text>
  <text class="csvg-muted" x="50" y="222">tokens on corporate servers.</text>
  <text class="csvg-mono" x="50" y="244">source-index cuts 96.2% bloat</text>

  <!-- Center: Local Lane -->
  <rect class="csvg-card-sage" x="312" y="114" width="256" height="146" rx="12"/>
  <text class="csvg-tag-sage" x="330" y="138">KEEP LOCAL (HOME SOLAR)</text>
  <text class="csvg-label" x="330" y="162">Everyday Chores</text>
  <text class="csvg-muted" x="330" y="186">• Boilerplate &amp; unit tests</text>
  <text class="csvg-muted" x="330" y="204">• File search &amp; summaries</text>
  <text class="csvg-muted" x="330" y="222">• Bounded 1–3 file diffs</text>
  <text class="csvg-muted" x="330" y="240">• First-pass code review</text>

  <!-- Right: Frontier Cloud Lane -->
  <rect class="csvg-card-accent" x="592" y="114" width="256" height="146" rx="12"/>
  <text class="csvg-tag-accent" x="610" y="138">BURST TO CLOUD (THE GRID)</text>
  <text class="csvg-label" x="610" y="162">Hard Reasoning Only</text>
  <text class="csvg-muted" x="610" y="186">• System architecture design</text>
  <text class="csvg-muted" x="610" y="204">• P0 security &amp; migrations</text>
  <text class="csvg-muted" x="610" y="222">• Multi-provider failover</text>
  <text class="csvg-muted" x="610" y="240">• Cross-model Council checks</text>

  <!-- Footer -->
  <rect class="csvg-strip" x="32" y="278" width="816" height="30" rx="8"/>
  <text class="csvg-mono" x="440" y="297" text-anchor="middle">Rent Claude, Gemini, Codex, or OpenRouter when stakes are high — never let one vendor meter every thought.</text>
</svg>"""
    return (
        svg,
        "Treat frontier cloud tokens like utility-grid surges: reserve rented reasoning for hard architecture and security work while routine tasks run locally.",
    )


def _svg_agent_os_runtime() -> tuple[str, str]:
    svg = """<svg class="concept-svg" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 880 332" role="img" aria-label="Layered Agent OS architecture showing replaceable AI models at the top, owned harness and runtime in the middle, and local files, repos, and human governance at the base">
  <title>Own the Runtime, Rent the Model: The Agent OS Stack</title>
  <rect class="csvg-bg" x="1" y="1" width="878" height="330" rx="16"/>
  <text class="csvg-kicker" x="32" y="34">AGENT OS &amp; RUNTIME · OWN THE STACK, SWAP THE MODELS</text>

  <!-- Layer 1: Swappable Models (Rented or Local) -->
  <rect class="csvg-card-teal" x="32" y="54" width="816" height="68" rx="12"/>
  <text class="csvg-tag-teal" x="52" y="77">LAYER 1 · SWAPPABLE MODELS (COMMODITIES)</text>
  <rect class="csvg-strip" x="52" y="86" width="180" height="26" rx="6"/>
  <text class="csvg-mono" x="142" y="103" text-anchor="middle">Free Local Models</text>
  <rect class="csvg-strip" x="246" y="86" width="136" height="26" rx="6"/>
  <text class="csvg-mono" x="314" y="103" text-anchor="middle">Claude Code</text>
  <rect class="csvg-strip" x="396" y="86" width="150" height="26" rx="6"/>
  <text class="csvg-mono" x="471" y="103" text-anchor="middle">Gemini / AGY</text>
  <rect class="csvg-strip" x="560" y="86" width="128" height="26" rx="6"/>
  <text class="csvg-mono" x="624" y="103" text-anchor="middle">Codex CLI</text>
  <rect class="csvg-strip" x="702" y="86" width="126" height="26" rx="6"/>
  <text class="csvg-mono" x="765" y="103" text-anchor="middle">OpenRouter</text>

  <!-- Connectors -->
  <line class="csvg-line-accent" x1="440" y1="122" x2="440" y2="140"/>

  <!-- Layer 2: Owned Runtime & Harness -->
  <rect class="csvg-card-accent" x="32" y="140" width="816" height="74" rx="12"/>
  <text class="csvg-tag-accent" x="52" y="164">LAYER 2 · YOUR RUNTIME &amp; HARNESS (YOU OWN THIS)</text>
  <text class="csvg-label" x="52" y="186">howl CLI · Beads Task DAG · Skills &amp; Standing Rules · 4-Zone Plugins · Zero-Drop Recovery</text>
  <text class="csvg-muted" x="52" y="203">Deterministic rails + isolated git worktrees + cross-project #bridge coordination</text>

  <!-- Connectors -->
  <line class="csvg-line-sage" x1="440" y1="214" x2="440" y2="232"/>

  <!-- Layer 3: Sovereignty Base -->
  <rect class="csvg-card-sage" x="32" y="232" width="400" height="50" rx="10"/>
  <text class="csvg-tag-sage" x="50" y="253">YOUR DATA &amp; MEMORY</text>
  <text class="csvg-muted" x="50" y="270">Repos, secrets &amp; FTS5 history stay on your disk</text>

  <rect class="csvg-card-rose" x="448" y="232" width="400" height="50" rx="10"/>
  <text class="csvg-tag-rose" x="466" y="253">HUMAN SOVEREIGNTY (TIER-3)</text>
  <text class="csvg-muted" x="466" y="270">Deploys, credentials &amp; spend require your approval</text>

  <rect class="csvg-strip" x="32" y="294" width="816" height="24" rx="6"/>
  <text class="csvg-mono" x="440" y="310" text-anchor="middle">Sovereignty means any model can be replaced tomorrow without losing your workflow, memory, or guardrails.</text>
</svg>"""
    return (
        svg,
        "Your Agent OS runtime keeps files, memory, task graphs, plugins, and Tier-3 human gates under your roof while AI models stay swappable above.",
    )


def _render_foundations_concept_visual(visual_id: str) -> str:
    """Render editorial SVG diagrams for the Foundations & Sovereignty concept group."""
    builders = {
        "decentralized-federation": _svg_decentralized_federation,
        "local-silicon-open-weight": _svg_local_silicon_open_weight,
        "frontier-cloud-tokens": _svg_frontier_cloud_tokens,
        "agent-os-runtime": _svg_agent_os_runtime,
    }
    builder = builders.get(visual_id)
    if builder is None:
        return ""
    svg_markup, caption = builder()
    return (
        '<figure class="diagram-figure concept-diagram-figure">'
        f'<div class="concept-svg-scroll">{svg_markup}</div>'
        f"<figcaption>{html.escape(caption)}</figcaption>"
        "</figure>"
    )


def _render_concept_page(
    concept: ConceptPage,
    groups: list[ConceptGroup],
    all_concepts: list[ConceptPage],
    md_text: str,
    route_map: dict[str, str],
    diagrams_mod: Any,
    *,
    base_url: str = DEFAULT_SITE_BASE_URL,
) -> tuple[str, list[dict[str, Any]]]:
    rendered_html, toc_items = render_markdown_with_toc(
        md_text, route_map, skip_first_h1=True
    )

    visual_html = _render_foundations_concept_visual(concept.visual_id)
    if not visual_html:
        visual_html = diagrams_mod.render_concept_visual(
            visual_kind=concept.visual_kind,
            visual_id=concept.visual_id,
            visual_focus=concept.visual_focus,
            concept_title=concept.title,
        )
    rendered_html = rendered_html.replace("<p>[[CONCEPT_VISUAL]]</p>", visual_html)

    toc_html = _render_toc_panel(toc_items, label="On This Page")
    md_key, md_file = _md_key_file_for_concept(concept)

    # Quick-Jump section pills near the top (all H2 headings)
    h2_items = [item for item in toc_items if item["level"] == 2]
    quickjump_links = "\n".join(
        f'<a class="quickjump-pill" href="#{html.escape(item["id"], quote=True)}">'
        f"{html.escape(item['text'])}</a>"
        for item in h2_items
    )
    quickjump_html = (
        '<nav class="concept-quickjump" aria-label="Quick-jump sections">'
        '<span class="quickjump-label">Jump to:</span>'
        f"{quickjump_links}"
        "</nav>"
        if quickjump_links
        else ""
    )

    # At-a-Glance key-value strip
    glance_html = ""
    if concept.glance:
        glance_cards = "\n".join(
            '<div class="concept-glance-item">'
            f'<dt>{html.escape(str(item.get("label", "")))}</dt>'
            f'<dd>{html.escape(str(item.get("value", "")))}</dd>'
            "</div>"
            for item in concept.glance
        )
        glance_html = f'<dl class="concept-glance-grid" aria-label="Concept at a glance">{glance_cards}</dl>'

    # Grouped 5-section Concept Sidebar
    concepts_by_group: dict[str, list[ConceptPage]] = {}
    for item in all_concepts:
        concepts_by_group.setdefault(item.group_key, []).append(item)

    sidebar_groups_html: list[str] = []
    for grp in groups:
        grp_links = "\n".join(
            f'<li><a href="{html.escape(c.route, quote=True)}"'
            f'{" aria-current=\"page\"" if c.slug == concept.slug else ""}>'
            f"{html.escape(c.title)}</a></li>"
            for c in concepts_by_group.get(grp.key, [])
        )
        sidebar_groups_html.append(
            '<div class="concept-sidebar-group">'
            f'<div class="concept-sidebar-group-title">{html.escape(grp.title)}</div>'
            f"<ul>{grp_links}</ul>"
            "</div>"
        )

    # Related Concepts card grid + companion deep reading
    concept_by_slug = {c.slug: c for c in all_concepts}
    related_cards_html: list[str] = []
    for rel_slug in concept.related_concepts:
        rel_c = concept_by_slug.get(rel_slug)
        if rel_c is None:
            continue
        related_cards_html.append(
            f'<a class="related-concept-card" href="{html.escape(rel_c.route, quote=True)}">'
            f'<span class="related-concept-group">{html.escape(rel_c.group)}</span>'
            f"<strong>{html.escape(rel_c.title)}</strong>"
            f"<span>{html.escape(rel_c.summary)}</span>"
            "</a>"
        )
    related_reading_html = ""
    if concept.related_reading:
        reading_pills = "\n".join(
            f'<a class="related-reading-pill" href="{html.escape(str(r["route"]), quote=True)}">'
            f'{html.escape(str(r["title"]))} &rarr;</a>'
            for r in concept.related_reading
        )
        related_reading_html = (
            '<div class="related-reading-row">'
            '<span class="related-reading-label">Deep-dive companion docs:</span>'
            f"{reading_pills}"
            "</div>"
        )
    related_block_html = (
        '<div class="related-concepts-block">'
        f'<div class="related-concepts-grid">{"".join(related_cards_html)}</div>'
        f"{related_reading_html}"
        "</div>"
        if related_cards_html
        else ""
    )

    # Sequential Prev / Next Concept links
    idx = next((k for k, c in enumerate(all_concepts) if c.slug == concept.slug), 0)
    prev_c = all_concepts[idx - 1] if idx > 0 else None
    next_c = all_concepts[idx + 1] if idx + 1 < len(all_concepts) else None

    nav_parts: list[str] = []
    if prev_c:
        nav_parts.append(
            f'<a class="article-nav-link" href="{html.escape(prev_c.route, quote=True)}">'
            f'<span class="article-nav-dir">&larr; Previous Concept</span>'
            f'<strong>{html.escape(prev_c.title)}</strong></a>'
        )
    else:
        nav_parts.append(
            '<a class="article-nav-link" href="/docs/concepts">'
            '<span class="article-nav-dir">&larr; Concepts Hub</span>'
            "<strong>Browse All 20 Concepts</strong></a>"
        )
    if next_c:
        nav_parts.append(
            f'<a class="article-nav-link" href="{html.escape(next_c.route, quote=True)}">'
            f'<span class="article-nav-dir">Next Concept &rarr;</span>'
            f'<strong>{html.escape(next_c.title)}</strong></a>'
        )
    else:
        nav_parts.append(
            '<a class="article-nav-link" href="/docs">'
            '<span class="article-nav-dir">Continue Exploring &rarr;</span>'
            "<strong>Browse Architecture Docs &amp; Field Guide</strong></a>"
        )

    visual_badge = (
        f"Interactive · {concept.visual_label}"
        if concept.visual_kind == "interactive"
        else f"Diagram · {concept.visual_label}"
    )

    body = f"""
    <section class="page-banner concept-banner">
      <div class="container">
        <div class="breadcrumb">
          <a href="/">Home</a><span>/</span>
          <a href="/docs">Docs</a><span>/</span>
          <a href="/docs/concepts">Concepts</a><span>/</span>
          <span>{html.escape(concept.title)}</span>
        </div>
        <p class="section-kicker">Concept {concept.order:02d} &middot; {html.escape(concept.group)}</p>
        <div class="article-meta-bar" aria-label="Concept metadata">
          <span class="meta-pill meta-pill-series">{html.escape(concept.group)}</span>
          <span class="meta-pill">Concept {concept.order} of {len(all_concepts)}</span>
          <span class="meta-pill meta-pill-time">{html.escape(concept.reading_time)}</span>
          <span class="meta-pill{' meta-pill-interactive' if concept.visual_kind == 'interactive' else ''}">{html.escape(visual_badge)}</span>
        </div>
        <h1 class="section-title">{html.escape(concept.title)}</h1>
        <p class="section-lead">{html.escape(concept.summary)}</p>
        {quickjump_html}
      </div>
    </section>
    <div class="article-shell">
      <div class="container doc-layout concept-layout">
        <aside class="doc-sidebar concept-sidebar" aria-label="Concept guides">
          <details class="doc-chapters-details" data-doc-chapters open>
            <summary class="toc-summary">
              <span>All 20 Concepts</span>
              <span class="toc-chevron" aria-hidden="true">&#9662;</span>
            </summary>
            <a class="sidebar-hub-link" href="/docs/concepts">&larr; Concepts Hub Overview</a>
            {''.join(sidebar_groups_html)}
          </details>
        </aside>
        <article class="doc-main"{_md_stamp(md_key, md_file)}>
          {glance_html}
          <div class="prose">
            {rendered_html}
          </div>
          {related_block_html}
          <nav class="article-nav" aria-label="Concept navigation">
            {''.join(nav_parts)}
          </nav>
        </article>
        {toc_html}
      </div>
    </div>
    """

    scripts: tuple[str, ...] = (
        (_static_asset_url("concepts.js"),) if concept.visual_kind == "interactive" else ()
    )
    page_html = _render_shell(
        title=f"{concept.title} — WolfePack Concepts",
        description=concept.summary,
        body_html=body,
        active_nav="concepts",
        og_image="/assets/blog-index-hero.jpg",
        canonical_path=concept.route,
        base_url=base_url,
        extra_scripts=scripts,
    )
    return page_html, toc_items


def _read_repo_version() -> str:
    version_path = REPO_ROOT / "VERSION"
    try:
        raw = version_path.read_text(encoding="utf-8").strip()
        if raw:
            return raw
    except OSError:
        pass
    return "1.6.1"


def _render_download_page(*, base_url: str = DEFAULT_SITE_BASE_URL) -> str:
    """Render `/download`: platform installers (Windows, macOS, Linux), CLI, and source quick-start."""
    version = html.escape(_read_repo_version())
    repo_url = "https://github.com/dion-hagan/wolfepack"
    releases_url = f"{repo_url}/releases"
    latest_release_url = f"{repo_url}/releases/latest"

    body = f"""
    <section class="page-banner">
      <div class="container">
        <div class="breadcrumb"><a href="/">Home</a><span>/</span><span>Download</span></div>
        <p class="section-kicker">Installers &amp; CLI &middot; Open Source</p>
        <h1 class="section-title">Download WolfePack &amp; WolfeDen</h1>
        <p class="section-lead">
          Install the WolfeDen desktop shell and <code>howl</code> CLI on your own machine &mdash;
          run free local open-weight models alongside Claude Code, Gemini/Antigravity, Codex CLI,
          and OpenRouter with zero cloud lock-in.
        </p>
        <div class="download-hero-actions">
          <a class="btn btn-primary" href="{releases_url}" target="_blank" rel="noopener noreferrer">View GitHub Releases &rarr;</a>
          <a class="btn-link-rule" href="{repo_url}" target="_blank" rel="noopener noreferrer">Browse Source on GitHub &rarr;</a>
        </div>
        <p class="download-version-meta">Current release tag: v{version} &middot; Desktop preview installers + cross-platform <code>howl</code> binaries</p>
      </div>
    </section>

    <section class="section" aria-labelledby="download-platforms-heading">
      <div class="container">
        <p class="section-kicker">Desktop &amp; CLI by Platform</p>
        <h2 id="download-platforms-heading" class="section-title mb-md">Choose Your Platform</h2>

        <div class="download-grid">
          <article class="download-card">
            <div class="download-card-head">
              <h3 class="download-card-os">Windows</h3>
              <span class="download-card-arch">x64 &middot; Desktop + CLI</span>
            </div>
            <p class="download-card-desc">
              Assisted per-user desktop installer with tray diagnostics, clean process supervision,
              and bundled <code>howl.exe</code> &mdash; installs under your local user profile with no
              admin elevation required.
            </p>
            <ul class="download-card-artifacts">
              <li>Desktop installer: <code>WolfeDen-&lt;ver&gt;-win-x64-unsigned.exe</code> (NSIS)</li>
              <li>Standalone CLI: <code>howl-windows-amd64.exe</code></li>
              <li>Requires Windows 10/11 (x64) + Python 3.11+</li>
            </ul>
            <p class="download-card-note">
              Early preview desktop builds are unsigned while Windows code signing completes for general availability.
            </p>
            <div class="download-card-actions">
              <a class="btn btn-primary btn-block" href="{releases_url}" target="_blank" rel="noopener noreferrer">Windows Releases &rarr;</a>
              <a class="btn-link-rule" href="{latest_release_url}" target="_blank" rel="noopener noreferrer">Latest <code>howl</code> binary &rarr;</a>
            </div>
          </article>

          <article class="download-card">
            <div class="download-card-head">
              <h3 class="download-card-os">macOS</h3>
              <span class="download-card-arch">Universal (Apple Silicon + Intel)</span>
            </div>
            <p class="download-card-desc">
              Universal desktop bundle (<code>arm64</code> + <code>x64</code>) with hardened runtime,
              unified-memory local inference advisor, and native <code>howl</code> binaries for
              Apple Silicon and Intel Macs.
            </p>
            <ul class="download-card-artifacts">
              <li>Desktop bundle: <code>WolfeDen-&lt;ver&gt;-mac-universal.dmg</code> / <code>.zip</code></li>
              <li>Standalone CLI: <code>howl-darwin-arm64</code> &amp; <code>howl-darwin-amd64</code></li>
              <li>Requires macOS 13+ &amp; Python 3.11+</li>
            </ul>
            <p class="download-card-note">
              Unsigned preview packaging &mdash; Apple notarization is in progress for external GA; building from source takes under two minutes.
            </p>
            <div class="download-card-actions">
              <a class="btn btn-primary btn-block" href="{releases_url}" target="_blank" rel="noopener noreferrer">macOS Releases &rarr;</a>
              <a class="btn-link-rule" href="{latest_release_url}" target="_blank" rel="noopener noreferrer">Latest <code>howl</code> binary &rarr;</a>
            </div>
          </article>

          <article class="download-card">
            <div class="download-card-head">
              <h3 class="download-card-os">Linux</h3>
              <span class="download-card-arch">x64 &amp; arm64 &middot; Desktop + CLI</span>
            </div>
            <p class="download-card-desc">
              Portable <code>AppImage</code> and Debian/Ubuntu <code>.deb</code> desktop packages plus
              static Go <code>howl</code> binaries for workstations, home labs, and headless LAN compute nodes.
            </p>
            <ul class="download-card-artifacts">
              <li>Desktop packages: <code>.AppImage</code> &amp; <code>.deb</code> (<code>x64</code> / <code>arm64</code>)</li>
              <li>Standalone CLI: <code>howl-linux-amd64</code> &amp; <code>howl-linux-arm64</code></li>
              <li>Requires glibc Linux + Python 3.11+</li>
            </ul>
            <p class="download-card-note">
              Works identically as a desktop command post or a headless local GPU / LAN PackWire worker node.
            </p>
            <div class="download-card-actions">
              <a class="btn btn-primary btn-block" href="{releases_url}" target="_blank" rel="noopener noreferrer">Linux Releases &rarr;</a>
              <a class="btn-link-rule" href="{latest_release_url}" target="_blank" rel="noopener noreferrer">Latest <code>howl</code> binary &rarr;</a>
            </div>
          </article>
        </div>

        <aside class="download-mobile-banner" aria-label="iOS and iPadOS companion app status">
          <div>
            <span class="charter-wip-tag">Mobile Companion &middot; In Progress</span>
            <h3>iOS &amp; iPadOS Companion App</h3>
            <p>
              A native iOS &amp; iPadOS companion app for remote status checks, Tier-3 human approvals,
              and push alerts is actively in progress (TestFlight preview upcoming). Today, you can
              already open your local WolfeDen securely from a phone or tablet browser over your
              private LAN or Tailscale.
            </p>
          </div>
          <a class="btn btn-primary btn-sm" href="/#early-access">Join Early Access for TestFlight &rarr;</a>
        </aside>
      </div>
    </section>

    <section class="section" aria-labelledby="download-source-heading">
      <div class="container">
        <p class="section-kicker">Try It Locally in 60 Seconds</p>
        <h2 id="download-source-heading" class="section-title mb-md">Run From Source or Launch the Zero-Risk Sandbox</h2>
        <div class="download-source-grid">
          <div class="download-source-box">
            <h3>1. Clone &amp; Launch the Day-0 Sandbox</h3>
            <p>
              Explore WolfeDen on an isolated localhost port with synthetic demo data and zero reads or
              writes to your real workspace.
            </p>
            <pre><code>git clone https://github.com/dion-hagan/wolfepack
cd wolfepack
python scripts/first-run-sandbox.py</code></pre>
          </div>
          <div class="download-source-box">
            <h3>2. Start Your Live Local Den</h3>
            <p>
              Ready to connect your own repos and local or cloud providers? Run the setup check and boot
              WolfeDen locally on port 4100.
            </p>
            <pre><code>howl doctor
howl den serve</code></pre>
          </div>
        </div>
      </div>
    </section>
    """

    return _render_shell(
        title="Download WolfePack & WolfeDen — Windows, macOS, Linux & CLI",
        description=(
            "Download WolfePack & WolfeDen installers and howl CLI binaries for Windows, macOS, "
            "and Linux, or run from source on GitHub. Native iOS & iPadOS companion app in progress."
        ),
        body_html=body,
        active_nav="download",
        og_image="/assets/blog-index-hero.jpg",
        canonical_path="/download",
        base_url=base_url,
    )


def _render_404_page(*, base_url: str = DEFAULT_SITE_BASE_URL) -> str:
    body = """
    <section class="page-banner">
      <div class="container-narrow">
        <p class="section-kicker">404 &middot; Route Not Found</p>
        <h1 class="section-title">That page is not in the command post.</h1>
        <p class="section-lead mb-md">
          Explore the overview, read our engineering stories, or dive into the architecture docs.
        </p>
        <div class="hero-actions">
          <a class="btn btn-primary" href="/">Return to Overview</a>
          <a class="btn btn-secondary" href="/blog">Engineering Blog</a>
          <a class="btn btn-secondary" href="/docs">Architecture Docs</a>
        </div>
      </div>
    </section>
    """
    return _render_shell(
        title="Page Not Found — WolfePack",
        description="Requested page was not found on WolfePack.",
        body_html=body,
        active_nav="",
        canonical_path="/",
        base_url=base_url,
        include_canonical=False,
        robots_meta="noindex, nofollow",
    )


def _xml_escape(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _render_sitemap_xml(
    posts: list[BlogPost],
    docs: list[DocPage],
    concepts: list[ConceptPage] | None = None,
    *,
    base_url: str,
) -> str:
    entries: list[tuple[str, str, str, str]] = [
        (absolute_url(base_url, "/"), _DEFAULT_DOC_UPDATED_DATE, "weekly", "1.0"),
        (absolute_url(base_url, "/download"), _DEFAULT_DOC_UPDATED_DATE, "weekly", "0.9"),
        (absolute_url(base_url, "/blog"), _DEFAULT_DOC_UPDATED_DATE, "weekly", "0.9"),
        (absolute_url(base_url, "/docs"), _DEFAULT_DOC_UPDATED_DATE, "weekly", "0.9"),
        (absolute_url(base_url, "/docs/concepts"), _DEFAULT_DOC_UPDATED_DATE, "weekly", "0.9"),
        (absolute_url(base_url, "/founder"), _DEFAULT_DOC_UPDATED_DATE, "monthly", "0.8"),
    ]
    for post in posts:
        entries.append(
            (
                absolute_url(base_url, post.route),
                post.published_date or _DEFAULT_DOC_UPDATED_DATE,
                "monthly",
                "0.8",
            )
        )
    for doc in docs:
        entries.append(
            (
                absolute_url(base_url, doc.route),
                doc.updated_date or _DEFAULT_DOC_UPDATED_DATE,
                "monthly",
                "0.8",
            )
        )
    for concept in concepts or []:
        entries.append(
            (
                absolute_url(base_url, concept.route),
                concept.updated_date or _DEFAULT_DOC_UPDATED_DATE,
                "monthly",
                "0.8",
            )
        )

    urls_xml = "\n".join(
        "  <url>\n"
        f"    <loc>{_xml_escape(loc)}</loc>\n"
        f"    <lastmod>{_xml_escape(lastmod)}</lastmod>\n"
        f"    <changefreq>{changefreq}</changefreq>\n"
        f"    <priority>{priority}</priority>\n"
        "  </url>"
        for loc, lastmod, changefreq, priority in entries
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{urls_xml}\n"
        "</urlset>\n"
    )


def _render_robots_txt(*, base_url: str) -> str:
    sitemap_url = absolute_url(base_url, "/sitemap.xml")
    return (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "\n"
        f"Sitemap: {sitemap_url}\n"
    )


def _render_rss_feed_xml(posts: list[BlogPost], *, base_url: str) -> str:
    blog_url = absolute_url(base_url, "/blog")
    feed_url = absolute_url(base_url, "/blog/feed.xml")
    ordered_posts = _sort_blog_posts_newest_first(posts)
    last_build = _format_rfc2822_date(
        ordered_posts[0].published_date if ordered_posts else _DEFAULT_DOC_UPDATED_DATE
    )
    items_xml: list[str] = []
    for post in ordered_posts:
        post_url = absolute_url(base_url, post.route)
        pub_rfc = _format_rfc2822_date(post.published_date)
        items_xml.append(
            "    <item>\n"
            f"      <title>{_xml_escape(post.title)}</title>\n"
            f"      <link>{_xml_escape(post_url)}</link>\n"
            f'      <guid isPermaLink="true">{_xml_escape(post_url)}</guid>\n'
            f"      <pubDate>{_xml_escape(pub_rfc)}</pubDate>\n"
            f"      <category>{_xml_escape(post.category)}</category>\n"
            f"      <description>{_xml_escape(post.summary)}</description>\n"
            "    </item>"
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">\n'
        "  <channel>\n"
        "    <title>WolfePack Engineering Blog</title>\n"
        f"    <link>{_xml_escape(blog_url)}</link>\n"
        f'    <atom:link href="{_xml_escape(feed_url)}" rel="self" type="application/rss+xml"/>\n'
        "    <description>Real engineering stories, verified benchmarks, and architectural deep dives from building WolfePack &amp; WolfeDen.</description>\n"
        "    <language>en-us</language>\n"
        f"    <lastBuildDate>{_xml_escape(last_build)}</lastBuildDate>\n"
        + "\n".join(items_xml)
        + "\n  </channel>\n</rss>\n"
    )


def _write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _verify_output(
    out_dir: pathlib.Path, valid_routes: set[str], *, base_url: str
) -> None:
    """Verify 0 missing assets, 0 broken internal links, and 0 forbidden GitHub leaks."""
    missing_assets: list[str] = []
    broken_links: list[str] = []
    leaks: list[str] = []

    text_exts = {".html", ".css", ".js", ".json", ".svg", ".xml", ".txt"}
    base_prefix = base_url.rstrip("/")

    for path in sorted(out_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in text_exts:
            continue
        rel = path.relative_to(out_dir).as_posix()
        content = path.read_text(encoding="utf-8", errors="replace")

        if _FORBIDDEN_OUTPUT_RE.search(content):
            leaks.append(rel)

        if path.suffix.lower() == ".html":
            for attr_url in re.findall(r'(?:src|href)="([^"]+)"', content):
                if attr_url.startswith(("/assets/", "/static/")):
                    # wp-643.26: cache-busting query strings (?v=<hash>) are part of
                    # the URL, not the path — check the file the path resolves to.
                    asset_path = attr_url.split("?", 1)[0].lstrip("/")
                    disk_target = out_dir / asset_path
                    if not disk_target.is_file():
                        missing_assets.append(f"{rel} -> {attr_url}")
                elif attr_url.startswith("/") and not attr_url.startswith("//"):
                    route_only = attr_url.split("#", 1)[0].split("?", 1)[0].rstrip("/") or "/"
                    if route_only.startswith("/api/"):
                        continue
                    if route_only not in valid_routes:
                        broken_links.append(f"{rel} -> {attr_url}")

            for og_url in re.findall(
                r'property="og:image"\s+content="([^"]+)"|name="twitter:image"\s+content="([^"]+)"',
                content,
            ):
                img_u = og_url[0] or og_url[1]
                if img_u.startswith(f"{base_prefix}/assets/"):
                    asset_rel = img_u[len(base_prefix) + 1 :]
                    if not (out_dir / asset_rel).is_file():
                        missing_assets.append(f"{rel} -> {img_u}")

    if leaks:
        raise RuntimeError(f"Forbidden GitHub repo/raw URL found in build output: {leaks}")
    if missing_assets:
        raise RuntimeError(f"Missing assets referenced in build output: {missing_assets[:10]}")
    if broken_links:
        raise RuntimeError(f"Broken internal routes referenced in build output: {broken_links[:10]}")


def build_site(
    *,
    wiki_dir: pathlib.Path = DEFAULT_WIKI_DIR,
    static_dir: pathlib.Path = DEFAULT_STATIC_DIR,
    concepts_dir: pathlib.Path = DEFAULT_CONCEPTS_DIR,
    content_dir: pathlib.Path = DEFAULT_CONTENT_DIR,
    out_dir: pathlib.Path = DEFAULT_OUT_DIR,
    base_url: str | None = None,
    ticker_baseline_path: pathlib.Path | None = DEFAULT_TICKER_BASELINE_PATH,
    ticker_base_count: int | None = None,
) -> BuildResult:
    """Compile `docs/wiki/` + `site/concepts/` + `site/static/` into a self-contained static `out_dir`."""
    wiki_dir = pathlib.Path(wiki_dir)
    static_dir = pathlib.Path(static_dir)
    concepts_dir = pathlib.Path(concepts_dir)
    content_dir = pathlib.Path(content_dir)
    out_dir = pathlib.Path(out_dir)
    resolved_base_url = normalize_base_url(base_url)

    if not wiki_dir.is_dir():
        raise FileNotFoundError(f"Wiki directory not found: {wiki_dir}")

    # wp-643.26: hash the static assets BEFORE any page renders so every emitted
    # /static/*.css|*.js reference carries its ?v=<sha256 prefix> cache buster.
    global _STATIC_ASSET_HASHES
    _STATIC_ASSET_HASHES = _compute_static_asset_hashes(static_dir)

    posts, docs, route_map = _discover_wiki_catalog(wiki_dir)
    concept_groups, concepts = _discover_concepts_catalog(concepts_dir)
    diagrams_mod = _load_concepts_diagrams_module(concepts_dir)
    for c in concepts:
        route_map[c.slug] = c.route
    route_map["concepts"] = "/docs/concepts"

    # Clean output directory deterministically
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Copy all wiki assets (all 50 illustrations & SVG diagrams)
    assets_src = wiki_dir / "assets"
    assets_dst = out_dir / "assets"
    assets_dst.mkdir(parents=True, exist_ok=True)
    copied_assets: list[str] = []
    if assets_src.is_dir():
        for asset_file in sorted(assets_src.iterdir()):
            if asset_file.is_file():
                shutil.copy2(asset_file, assets_dst / asset_file.name)
                copied_assets.append(asset_file.name)

    # Copy static CSS/JS
    static_dst = out_dir / "static"
    static_dst.mkdir(parents=True, exist_ok=True)
    if static_dir.is_dir():
        for static_file in sorted(static_dir.iterdir()):
            if static_file.is_file():
                shutil.copy2(static_file, static_dst / static_file.name)

    # Copy root favicon suite to dist root so browser/OS root probes resolve directly
    for icon_name in ("favicon.svg", "favicon.ico", "apple-touch-icon.png"):
        icon_src = static_dir / icon_name
        if icon_src.is_file():
            shutil.copy2(icon_src, out_dir / icon_name)

    pages_written = 0
    valid_routes: set[str] = {
        "/",
        "/download",
        "/blog",
        "/docs",
        "/docs/concepts",
        "/founder",
        "/charter",
        "/404",
        "/favicon.svg",
        "/favicon.ico",
        "/apple-touch-icon.png",
        "/manifest.json",
        "/ticker-seed.json",
        "/search-index.json",
        "/sitemap.xml",
        "/robots.txt",
        "/blog/feed.xml",
    }
    search_entries: list[dict[str, Any]] = []

    ticker_seed = _compute_ticker_seed(
        baseline_path=ticker_baseline_path,
        base_count_override=ticker_base_count,
    )
    _write_text(
        out_dir / "ticker-seed.json",
        json.dumps(ticker_seed, indent=2) + "\n",
    )

    # Founder Mode Phase 1 (wp-643.39): load the editable copy for /, /founder and
    # /charter once. Each renderer stamps data-copy-key / data-copy-mode attributes
    # and records its keys into a per-page manifest merged into copy-manifest.json.
    site_copy = _load_site_copy(content_dir)
    landing_copy_manifest: dict[str, Any] = {}
    founder_copy_manifest: dict[str, Any] = {}
    charter_copy_manifest: dict[str, Any] = {}

    # Landing page
    _write_text(
        out_dir / "index.html",
        _render_landing_page(
            posts,
            docs,
            base_url=resolved_base_url,
            ticker_seed=ticker_seed,
            copy=site_copy["landing"],
            copy_manifest=landing_copy_manifest,
            content_dir=content_dir,
        ),
    )
    pages_written += 1

    # Founder story page
    _write_text(
        out_dir / "founder" / "index.html",
        _render_founder_page(
            posts,
            base_url=resolved_base_url,
            copy=site_copy["founder"],
            copy_manifest=founder_copy_manifest,
        ),
    )
    pages_written += 1
    search_entries.append(
        {
            "type": "page",
            "title": "Dion Hagan — Founder Story: From Airbnb CI/CD & Spinnaker to ADLC & WolfeDen",
            "route": "/founder",
            "slug": "founder",
            "badge": "Founder",
            "category": "Origin & Philosophy",
            "section": "Founder",
            "reading_time": "5 min read",
            "date": _format_iso_date_label(_DEFAULT_DOC_UPDATED_DATE),
            "summary": (
                "Hi, I'm Dion Hagan. After studying Computer Science at Harvard, my eight years in "
                "Airbnb Production Infrastructure — CI/CD, Spinnaker pipelines, and early AI tooling "
                "like spinnaker-mcp — led me to build WolfePack and WolfeDen, a fast, guardrail-first "
                "local agent studio inspired by Hugo."
            ),
            "headings": [
                "Eight Years of Airbnb Infrastructure — and Why I'm Evolving the Agent Development Lifecycle",
                "The Inflection Point: Early AI Tooling at Scale",
                "From Spinnaker Pipelines to the ADLC Command Post",
                "Three Pillars I Carried Over From Production Infrastructure",
                "Further Reading & Next Steps",
            ],
            "body": (
                "Dion Hagan — my founder story (WolfePack, WolfeDen, Hugo — my dog and the muse "
                "behind WolfePack): I studied Computer Science at Harvard and spent eight years in "
                "Airbnb Production Infrastructure across CI/CD and DLC, spearheading the migration "
                "of thousands of Airbnb microservices onto Spinnaker pipelines with built-in "
                "validation guardrails - less babysitting, more confidence. Early AI tooling at "
                "Airbnb: I prototyped spinnaker-mcp and an "
                "in-house CLI workflow right around when Claude first launched. The Inflection "
                "Point: Early AI Tooling at Scale — I left Airbnb grateful for eight years of "
                "extraordinary peers and infrastructure craft to build the fast, guardrail-first "
                "local agent studio I wished existed from day one, co-evolved daily with the "
                "WolfePack agents themselves. How that shaped WolfeDen and the Agent Development "
                "Lifecycle (ADLC): isolated git worktrees, git-native Beads task graphs, hermetic "
                "unit and E2E test tracks, read-only Reviewer Pups, 2-strike stop-early escalation, "
                "Tier-3 human locks, and the Pack Stride operating rhythm. Platform philosophy: we "
                "provide the Lego blocks, you build the castle. Power taken away from cloud AI "
                "compute providers and returned to solo developers - hybrid free local compute "
                "(any VRAM or unified RAM you have) plus interchangeable cloud providers, never "
                "chained to one vendor. Further reading: my Forbes Tech Council essay The Agent Development "
                "Lifecycle Is The New CI/CD and Engineering Blog Story 13 on local AI, cloud "
                "freedom, and Pack Stride."
            ),
        }
    )

    # Download page (installers by platform + CLI + source quick-start)
    _write_text(
        out_dir / "download" / "index.html",
        _render_download_page(base_url=resolved_base_url),
    )
    pages_written += 1
    search_entries.append(
        {
            "type": "page",
            "title": "Download WolfePack & WolfeDen — Windows, macOS, Linux & CLI",
            "route": "/download",
            "slug": "download",
            "badge": "Download",
            "category": "Installers & CLI",
            "section": "Download",
            "reading_time": "2 min read",
            "date": _format_iso_date_label(_DEFAULT_DOC_UPDATED_DATE),
            "summary": (
                "Download WolfeDen desktop installers and howl CLI binaries for Windows, macOS, "
                "and Linux, run the Day-0 sandbox from GitHub, or track iOS/iPadOS companion progress."
            ),
            "headings": [
                "Choose Your Platform",
                "Windows",
                "macOS",
                "Linux",
                "iOS & iPadOS Companion App",
                "Run From Source or Launch the Zero-Risk Sandbox",
            ],
            "body": (
                "Download WolfePack and WolfeDen desktop installers and howl CLI binaries for "
                "Windows NSIS exe, macOS Universal dmg/zip Apple Silicon and Intel, Linux AppImage "
                "and deb, GitHub Releases, git clone source install, first-run sandbox, and native "
                "iOS and iPadOS companion app in progress."
            ),
        }
    )

    # 404 page
    _write_text(out_dir / "404.html", _render_404_page(base_url=resolved_base_url))
    pages_written += 1

    # Unlisted WIP Cooperative Charter page (intentionally omitted from nav, sitemap & search)
    _write_text(
        out_dir / "charter" / "index.html",
        _render_charter_page(
            base_url=resolved_base_url,
            copy=site_copy["charter"],
            copy_manifest=charter_copy_manifest,
        ),
    )
    pages_written += 1

    # Unlisted plain-human broadsheet preview (intentionally omitted from nav,
    # footer, sitemap, robots.txt, search-index, manifest counts, and copy-manifest).
    _write_text(
        out_dir / "manifesto" / "index.html",
        _render_manifesto_page(content_dir=content_dir),
    )

    # Blog index + individual blog posts
    _write_text(
        out_dir / "blog" / "index.html",
        _render_blog_index(posts, base_url=resolved_base_url),
    )
    pages_written += 1

    for idx, post in enumerate(posts):
        md_text = (wiki_dir / post.source_file).read_text(encoding="utf-8")
        prev_p = posts[idx - 1] if idx > 0 else None
        next_p = posts[idx + 1] if idx + 1 < len(posts) else None
        html_doc, toc_items = _render_blog_post(
            post, md_text, route_map, prev_p, next_p, base_url=resolved_base_url
        )
        _write_text(out_dir / "blog" / post.slug / "index.html", html_doc)
        valid_routes.add(post.route)
        pages_written += 1
        search_entries.append(
            {
                "type": "blog",
                "title": post.title,
                "route": post.route,
                "slug": post.slug,
                "badge": f"Story {post.number}",
                "category": post.category,
                "section": post.section,
                "reading_time": post.reading_time,
                "date": post.published_label,
                "summary": post.summary,
                "headings": [h["text"] for h in toc_items],
                "body": _extract_searchable_body(md_text),
            }
        )

    # Docs index + individual doc pages
    _write_text(
        out_dir / "docs" / "index.html",
        _render_docs_index(docs, base_url=resolved_base_url),
    )
    pages_written += 1

    for doc in docs:
        md_text = (wiki_dir / doc.source_file).read_text(encoding="utf-8")
        html_doc, toc_items = _render_doc_page(
            doc,
            docs,
            md_text,
            route_map,
            base_url=resolved_base_url,
            post_count=len(posts),
        )
        _write_text(out_dir / "docs" / doc.slug / "index.html", html_doc)
        valid_routes.add(doc.route)
        pages_written += 1
        search_entries.append(
            {
                "type": "doc",
                "title": doc.title,
                "route": doc.route,
                "slug": doc.slug,
                "badge": f"Guide {doc.order}",
                "category": doc.group,
                "section": doc.group,
                "reading_time": doc.reading_time,
                "date": "",
                "summary": doc.summary,
                "headings": [h["text"] for h in toc_items],
                "body": _extract_searchable_body(md_text),
            }
        )

    # Concepts hub + 20 individual concept pages
    _write_text(
        out_dir / "docs" / "concepts" / "index.html",
        _render_concepts_index(concept_groups, concepts, base_url=resolved_base_url),
    )
    pages_written += 1
    search_entries.append(
        {
            "type": "page",
            "title": "Concepts Hub — 20 Plain-English Guides & 6 Interactive Simulators",
            "route": "/docs/concepts",
            "slug": "concepts",
            "badge": "Concepts Hub",
            "category": "Documentation",
            "section": "Concepts",
            "reading_time": "20 guides",
            "date": "",
            "summary": (
                "Explore all 20 WolfePack core concepts across Pack Hierarchy, Workspaces, "
                "Observability & Cadence, Companion Core Concepts, and Foundations & Sovereignty "
                "with 6 interactive simulators."
            ),
            "headings": [g.title for g in concept_groups],
            "body": " ".join(f"{c.title} {c.summary}" for c in concepts)[:1800],
        }
    )

    for concept in concepts:
        md_text = (concepts_dir / concept.source_file).read_text(encoding="utf-8")
        html_doc, toc_items = _render_concept_page(
            concept,
            concept_groups,
            concepts,
            md_text,
            route_map,
            diagrams_mod,
            base_url=resolved_base_url,
        )
        _write_text(out_dir / "docs" / "concepts" / concept.slug / "index.html", html_doc)
        valid_routes.add(concept.route)
        pages_written += 1
        search_entries.append(
            {
                "type": "concept",
                "title": concept.title,
                "route": concept.route,
                "slug": concept.slug,
                "badge": f"Concept {concept.order:02d}",
                "category": concept.group,
                "section": concept.group,
                "reading_time": concept.reading_time,
                "date": "",
                "summary": concept.summary,
                "headings": [h["text"] for h in toc_items],
                "body": _extract_searchable_body(
                    md_text.replace("[[CONCEPT_VISUAL]]", concept.visual_label)
                ),
            }
        )

    # SEO & Discovery artifacts: sitemap.xml, robots.txt, blog/feed.xml, search-index.json
    _write_text(
        out_dir / "sitemap.xml",
        _render_sitemap_xml(posts, docs, concepts, base_url=resolved_base_url),
    )
    _write_text(
        out_dir / "robots.txt",
        _render_robots_txt(base_url=resolved_base_url),
    )
    _write_text(
        out_dir / "blog" / "feed.xml",
        _render_rss_feed_xml(posts, base_url=resolved_base_url),
    )
    _write_text(
        out_dir / "search-index.json",
        json.dumps(
            {
                "schema_version": 1,
                "count": len(search_entries),
                "entries": search_entries,
            },
            separators=(",", ":"),
            ensure_ascii=False,
        )
        + "\n",
    )

    # Manifest JSON for `/` and `site/server.py`
    manifest: dict[str, Any] = {
        "schema_version": 2,
        "base_url": resolved_base_url,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "routes": {
            "sitemap": "/sitemap.xml",
            "robots": "/robots.txt",
            "feed": "/blog/feed.xml",
            "search_index": "/search-index.json",
            "download": "/download",
            "founder": "/founder",
            "concepts": "/docs/concepts",
        },
        "counts": {
            "posts": len(posts),
            "docs": len(docs),
            "concepts": len(concepts),
            "assets": len(copied_assets),
            "pages": pages_written,
        },
        "posts": [asdict(p) for p in posts],
        "docs": [asdict(d) for d in docs],
        "concepts": [asdict(c) for c in concepts],
        "assets": [f"/assets/{name}" for name in copied_assets],
    }
    _write_text(out_dir / "manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")

    # Founder Mode Phase 3 (wp-643.41): the Markdown allow-list maps every
    # stamped data-md-source key (blog./docs./concepts. + slug) to its
    # repo-relative .md source, kind, route and title so Phase 3 server-side
    # editing validates against exactly the pages this build emitted.
    markdown_manifest: dict[str, Any] = {}
    for post in posts:
        md_key, md_file = _md_key_file_for_post(post)
        markdown_manifest[md_key] = {
            "file": md_file, "kind": "blog", "route": post.route, "title": post.title,
        }
    for doc in docs:
        md_key, md_file = _md_key_file_for_doc(doc)
        markdown_manifest[md_key] = {
            "file": md_file, "kind": "doc", "route": doc.route, "title": doc.title,
        }
    for concept in concepts:
        md_key, md_file = _md_key_file_for_concept(concept)
        markdown_manifest[md_key] = {
            "file": md_file, "kind": "concept", "route": concept.route, "title": concept.title,
        }

    # Founder Mode Phase 1 (wp-643.39): the copy manifest maps every stamped
    # data-copy-key to its content file, page, key and edit mode so Phase 2 can
    # validate server-side copy edits against exactly the keys this build emitted.
    copy_manifest: dict[str, Any] = {
        "schema": COPY_SCHEMA_ID,
        "pages": list(COPY_PAGES),
        "keys": {
            **landing_copy_manifest,
            **founder_copy_manifest,
            **charter_copy_manifest,
        },
        "markdown": markdown_manifest,
    }
    _write_text(
        out_dir / "copy-manifest.json",
        json.dumps(copy_manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
    )

    # Strict post-build audit
    _verify_output(out_dir, valid_routes, base_url=resolved_base_url)

    return BuildResult(
        out_dir=out_dir,
        posts=posts,
        docs=docs,
        concepts=concepts,
        assets=copied_assets,
        pages_written=pages_written,
        base_url=resolved_base_url,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build the WolfePack public static site.")
    parser.add_argument("--wiki-dir", type=pathlib.Path, default=DEFAULT_WIKI_DIR)
    parser.add_argument("--static-dir", type=pathlib.Path, default=DEFAULT_STATIC_DIR)
    parser.add_argument("--concepts-dir", type=pathlib.Path, default=DEFAULT_CONCEPTS_DIR)
    parser.add_argument(
        "--content-dir",
        type=pathlib.Path,
        default=DEFAULT_CONTENT_DIR,
        help="Directory holding the editable site copy JSON files (landing/founder/charter)",
    )
    parser.add_argument("--out-dir", type=pathlib.Path, default=DEFAULT_OUT_DIR)
    parser.add_argument(
        "--base-url",
        type=str,
        default=None,
        help="Canonical site base URL (defaults to SITE_BASE_URL env var or https://wolfepack.dev)",
    )
    parser.add_argument(
        "--ticker-baseline",
        type=pathlib.Path,
        default=DEFAULT_TICKER_BASELINE_PATH,
        help="Path to checked-in ticker baseline JSON file",
    )
    parser.add_argument(
        "--ticker-base-count",
        type=int,
        default=None,
        help="Optional minimum commit ticker count override (also reads TICKER_BASE_COUNT env)",
    )
    args = parser.parse_args(argv)

    result = build_site(
        wiki_dir=args.wiki_dir,
        static_dir=args.static_dir,
        concepts_dir=args.concepts_dir,
        content_dir=args.content_dir,
        out_dir=args.out_dir,
        base_url=args.base_url,
        ticker_baseline_path=args.ticker_baseline,
        ticker_base_count=args.ticker_base_count,
    )
    ticker_count = 0
    try:
        ticker_count = int(
            json.loads((result.out_dir / "ticker-seed.json").read_text(encoding="utf-8")).get("count", 0)
        )
    except (OSError, ValueError, TypeError):
        pass
    print(
        f"Built WolfePack site -> {result.out_dir} "
        f"({len(result.posts)} posts, {len(result.docs)} docs, "
        f"{len(result.concepts)} concepts, {len(result.assets)} assets, "
        f"{result.pages_written} HTML pages, ticker={ticker_count}, base_url={result.base_url})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
