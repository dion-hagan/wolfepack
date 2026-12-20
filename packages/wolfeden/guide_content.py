"""Zero-dependency, thread-safe, mtime-cached parser for docs/glossary.md and docs/faq.md.

Produces structured JSON consumed by WolfeDen's read-only ``GET /api/guide/content``
endpoint so the in-app Guide (``/guide``) stays live and synchronized with the
canonical markdown docs maintained via ``/glossary`` and ``/faq``.
"""

from __future__ import annotations

import copy
import datetime as _datetime
import pathlib
import re
import threading
from typing import Any

ROOT_DIR = pathlib.Path(__file__).resolve().parent.parent.parent
DEFAULT_DOCS_DIR = ROOT_DIR / "docs"
DEFAULT_GLOSSARY_PATH = DEFAULT_DOCS_DIR / "glossary.md"
DEFAULT_FAQ_PATH = DEFAULT_DOCS_DIR / "faq.md"

_CACHE_LOCK = threading.Lock()
_CACHE: dict[tuple[str, str], tuple[tuple[bool, int, int], tuple[bool, int, int], dict[str, Any]]] = {}

_H2_RE = re.compile(r"^##\s+(?:(\d+)\.\s*)?(.+?)\s*$")
_H3_RE = re.compile(r"^###\s+(.+?)\s*$")
_HR_RE = re.compile(r"^-{3,}\s*$")
_BULLET_FIELD_RE = re.compile(r"^-\s+\*\*([^*]+?):\*\*\s*(.*)$")
_TRAILING_ITALIC_NOTE_RE = re.compile(r"\s*\*+\([^()]*\)\*+\s*$")
_PAREN_RE = re.compile(r"\(([^()]*)\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_GLOSSARY_HASH_RE = re.compile(r"(?:glossary\.md)?#([a-z0-9][a-z0-9-]*)", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^\s*```")
_HTTP_STATUS_RE = re.compile(r"\b([45]\d{2})\b")
_HTTP_STATUS_CODE_PAIR_RE = re.compile(r"^[45]\d{2}\s+([a-z][a-z0-9_.-]{2,31})$", re.IGNORECASE)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_CLEAN_TAG_RE = re.compile(r"^(?:\.|/)?[a-z][a-z0-9_.-]{1,31}$")
_BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*]+)\*(?!\*)")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9`\"'])")
_ABBREV_END_RE = re.compile(r"\b(?:e\.g|i\.e|vs|etc|approx|no)\.$", re.IGNORECASE)
_EDITORIAL_ALIAS_RE = re.compile(r"\b(?:working term|ceo terminology|see ceo)\b", re.IGNORECASE)
_ALIAS_SPLIT_RE = re.compile(r"\s+/\s+|\s*;\s*|\s+[\u2014\u2013]\s+")
_BACKTICK_LIST_RE = re.compile(r"^\s*`[^`]+`(?:\s*,\s*`[^`]+`)+\s*$")
_SHORT_DEF_MAX = 240
_FAQ_SLUG_MAX = 64

_GLOSSARY_FIELD_MAP = {
    "plain english": "plain_english",
    "where you see it": "where_you_see_it",
    "why it matters": "why_it_matters",
    "rule of thumb": "rule_of_thumb",
    "dont confuse with": "dont_confuse_with",
    "dont confuse them": "dont_confuse_with",
    "don't confuse with": "dont_confuse_with",
    "don't confuse them": "dont_confuse_with",
}

_FAQ_KIND_MAP = {
    "quick fix": "quick_fix",
    "why this happens": "why_it_happens",
    "how to avoid it next time": "how_to_avoid",
    "how to avoid it": "how_to_avoid",
}


def slugify(text: str, max_len: int = 0) -> str:
    """Convert heading text to a URL-safe lowercase hyphenated slug."""
    s = (text or "").lower()
    s = s.replace("&", " ")
    s = s.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
    s = s.replace("\u2018", "").replace("\u2019", "").replace("'", "")
    s = s.replace("\u201c", "").replace("\u201d", "").replace('"', "")
    s = s.replace("`", "")
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    if max_len > 0 and len(s) > max_len:
        cut = s.rfind("-", 0, max_len + 1)
        if cut > 0:
            s = s[:cut].rstrip("-")
        else:
            s = s[:max_len].rstrip("-")
    return s


def clear_guide_content_cache() -> None:
    """Clear the mtime-keyed guide content cache (thread-safe; useful for tests)."""
    with _CACHE_LOCK:
        _CACHE.clear()


def _resolve_path_str(path: pathlib.Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def _file_sig(path: pathlib.Path) -> tuple[bool, int, int]:
    try:
        st = path.stat()
    except OSError:
        return (False, 0, 0)
    if not path.is_file():
        return (False, 0, 0)
    return (True, int(st.st_mtime_ns), int(st.st_size))


def _unique_slug(base: str, seen: dict[str, int]) -> str:
    slug = base or "item"
    count = seen.get(slug, 0)
    if count == 0:
        seen[slug] = 1
        return slug
    n = count + 1
    while f"{slug}-{n}" in seen:
        n += 1
    candidate = f"{slug}-{n}"
    seen[slug] = n
    seen[candidate] = 1
    return candidate


def _strip_markdown(text: str) -> str:
    s = _MD_LINK_RE.sub(r"\1", text or "")
    s = _BOLD_RE.sub(r"\1", s)
    s = _ITALIC_RE.sub(r"\1", s)
    s = s.replace("`", "")
    s = s.replace("**", "").replace("*", "")
    return s


def _strip_outer_quotes(text: str) -> str:
    s = (text or "").strip()
    if len(s) >= 2:
        if (s[0] == '"' and s[-1] == '"') or (s[0] == "\u201c" and s[-1] == "\u201d"):
            return s[1:-1].strip()
    return s


def _make_short_def(plain_english: str, fallback_md: str = "", max_len: int = _SHORT_DEF_MAX) -> str:
    source = (plain_english or fallback_md or "").strip()
    if not source:
        return ""
    cleaned_lines: list[str] = []
    for raw in source.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("- "):
            line = line[2:].strip()
        cleaned_lines.append(_strip_markdown(line))
    flat = re.sub(r"\s+", " ", " ".join(cleaned_lines)).strip()
    if not flat:
        return ""

    # Pick the first complete sentence unless it ends with ":" (intro to sub-bullets).
    start = 0
    while True:
        match = _SENTENCE_SPLIT_RE.search(flat, start)
        if not match:
            break
        candidate = flat[: match.start()].strip()
        if _ABBREV_END_RE.search(candidate):
            start = match.end()
            continue
        if len(candidate) <= max_len:
            return candidate
        break

    if len(flat) <= max_len:
        return flat

    limit = max(1, max_len - 3)
    cut = flat.rfind(" ", 0, limit + 1)
    if cut <= 0:
        cut = limit
    return flat[:cut].rstrip(" ,;:-") + "..."


def _dedent_continuation(line: str, spaces: int = 2) -> str:
    if line.startswith(" " * spaces):
        return line[spaces:]
    if line.startswith("\t"):
        return line[1:]
    return line.lstrip(" ") if line.startswith(" ") else line


def _clean_block_lines(lines: list[str]) -> str:
    trimmed = list(lines)
    while trimmed and not trimmed[-1].strip():
        trimmed.pop()
    while trimmed and not trimmed[0].strip():
        trimmed.pop(0)
    return "\n".join(trimmed).strip()


def _parse_bullet_blocks(body_lines: list[str]) -> list[tuple[str, str]]:
    """Extract ordered ``(label, markdown)`` pairs from top-level ``- **Label:**`` bullets.

    Preserves indented sub-bullets, numbered sub-lists, multi-line continuations, and
    fenced code blocks (dedenting the 2-space bullet continuation indent).
    """
    blocks: list[tuple[str, str]] = []
    cur_label: str | None = None
    cur_lines: list[str] = []
    in_fence = False

    def flush() -> None:
        nonlocal cur_label, cur_lines
        if cur_label is not None:
            blocks.append((cur_label, _clean_block_lines(cur_lines)))
        cur_label = None
        cur_lines = []

    for raw_line in body_lines:
        stripped = raw_line.strip()
        if not in_fence:
            field_match = _BULLET_FIELD_RE.match(raw_line)
            if field_match:
                flush()
                cur_label = field_match.group(1).strip()
                first_rest = field_match.group(2).rstrip()
                if first_rest:
                    cur_lines.append(first_rest)
                continue
        if cur_label is None:
            continue
        if not stripped:
            cur_lines.append("")
            continue
        # Only dedent continuation lines belonging to this bullet.
        if raw_line.startswith((" ", "\t")):
            line_out = _dedent_continuation(raw_line, 2).rstrip()
            cur_lines.append(line_out)
            if _CODE_FENCE_RE.match(line_out):
                in_fence = not in_fence
        elif in_fence:
            line_out = raw_line.rstrip()
            cur_lines.append(line_out)
            if _CODE_FENCE_RE.match(line_out):
                in_fence = False
        else:
            # Unindented non-bullet prose closes the active bullet block.
            flush()

    flush()
    return blocks


def _split_alias_segment(raw_inner: str) -> list[str]:
    inner = raw_inner.strip()
    if not inner or _EDITORIAL_ALIAS_RE.search(inner):
        return []
    parts: list[str] = []
    if _BACKTICK_LIST_RE.match(inner):
        chunks = [c.strip() for c in inner.split(",")]
    else:
        chunks = _ALIAS_SPLIT_RE.split(inner)
    for chunk in chunks:
        cleaned = chunk.replace("`", "").strip()
        cleaned = re.sub(r"\s+", " ", cleaned)
        if not cleaned or _EDITORIAL_ALIAS_RE.search(cleaned):
            continue
        parts.append(cleaned)
    return parts


def _parse_glossary_heading(heading: str) -> tuple[str, list[str]]:
    cleaned = _TRAILING_ITALIC_NOTE_RE.sub("", heading.strip()).strip()
    aliases: list[str] = []
    seen_alias: set[str] = set()

    def collect_paren(match: re.Match[str]) -> str:
        for alias in _split_alias_segment(match.group(1)):
            key = alias.lower()
            if key not in seen_alias:
                seen_alias.add(key)
                aliases.append(alias)
        return " "

    term_raw = _PAREN_RE.sub(collect_paren, cleaned)
    term_raw = term_raw.replace("`", "")
    term = re.sub(r"\s+", " ", term_raw).strip()
    if not term:
        term = cleaned.replace("`", "").strip()
    return term, aliases


def _compile_alias_patterns(terms: list[dict[str, Any]]) -> list[tuple[str, re.Pattern[str], int]]:
    """Build match patterns for resolving ``see_also`` glossary cross-references."""
    entries: list[tuple[str, re.Pattern[str], int]] = []
    seen_pairs: set[tuple[str, str]] = set()
    for term_obj in terms:
        slug = term_obj["slug"]
        candidates = [term_obj["term"]] + list(term_obj.get("aliases") or [])
        # Also allow matching the short leading side of "A vs. B" or "A / B" titles carefully.
        for raw in candidates:
            cand = (raw or "").strip()
            if len(cand) < 2:
                continue
            key = (slug, cand.lower())
            if key in seen_pairs:
                continue
            # Skip noisy generic / path-like fragments.
            if cand.lower() in {"general", "item", "ctx", "ro", "rw"}:
                continue
            if cand.startswith(("http://", "https://")):
                continue
            cand_clean = cand.replace("`", "")
            if " " not in cand_clean and len(cand_clean) <= 3:
                # Short acronyms / proper terms (e.g. TPS, KV, Pup) match case-sensitively only.
                if not any(ch.isupper() for ch in cand_clean) or not re.match(r"^[A-Za-z0-9#/%]{2,3}$", cand_clean):
                    continue
                pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(cand_clean)}(?![A-Za-z0-9_])")
            else:
                pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(cand_clean)}(?![A-Za-z0-9_])", re.IGNORECASE)
            seen_pairs.add(key)
            entries.append((slug, pat, len(cand)))
    # Prefer longer, more specific phrases first.
    entries.sort(key=lambda item: item[2], reverse=True)
    return entries


def _populate_glossary_see_also(terms: list[dict[str, Any]]) -> None:
    slug_set = {t["slug"] for t in terms}
    patterns = _compile_alias_patterns(terms)

    for term_obj in terms:
        own_slug = term_obj["slug"]
        details = term_obj["details"]
        ordered_sections = [
            details.get("dont_confuse_with", ""),
            details.get("why_it_matters", ""),
            details.get("rule_of_thumb", ""),
            details.get("plain_english", ""),
        ]
        found: list[str] = []
        found_set: set[str] = {own_slug}

        def add_slug(candidate_slug: str) -> None:
            if candidate_slug in slug_set and candidate_slug not in found_set and len(found) < 5:
                found_set.add(candidate_slug)
                found.append(candidate_slug)

        # 1. Explicit markdown links / hash references.
        for section in ordered_sections:
            if not section:
                continue
            for link_match in _GLOSSARY_HASH_RE.finditer(section):
                target = link_match.group(1).lower()
                if target in slug_set:
                    add_slug(target)
                else:
                    # Handle prefix match for legacy long anchors.
                    for s in slug_set:
                        if target.startswith(s + "-"):
                            add_slug(s)
                            break

        # 2. Bold spans referencing another term/alias.
        if len(found) < 5:
            for section in ordered_sections:
                if not section:
                    continue
                for bold_match in _BOLD_RE.finditer(section):
                    bold_text = bold_match.group(1)
                    for target_slug, pat, _ in patterns:
                        if target_slug in found_set:
                            continue
                        if pat.search(bold_text):
                            add_slug(target_slug)
                            if len(found) >= 5:
                                break
                    if len(found) >= 5:
                        break
                if len(found) >= 5:
                    break

        # 3. Exact phrase matches across prioritized fields.
        if len(found) < 5:
            for section in ordered_sections:
                if not section:
                    continue
                plain = _strip_markdown(section)
                for target_slug, pat, _ in patterns:
                    if target_slug in found_set:
                        continue
                    if pat.search(plain):
                        add_slug(target_slug)
                        if len(found) >= 5:
                            break
                if len(found) >= 5:
                    break

        term_obj["see_also"] = found


def _parse_sections(text: str) -> list[tuple[int | None, str, list[tuple[str, list[str]]]]]:
    """Split markdown into ``(category_number, category_title, [(h3_heading, body_lines), ...])``."""
    sections: list[tuple[int | None, str, list[tuple[str, list[str]]]]] = []
    cur_num: int | None = None
    cur_cat: str | None = None
    cur_items: list[tuple[str, list[str]]] = []
    cur_h3: str | None = None
    cur_lines: list[str] = []
    in_fence = False

    def flush_h3() -> None:
        nonlocal cur_h3, cur_lines
        if cur_h3 is not None:
            while cur_lines and (_HR_RE.match(cur_lines[-1]) or not cur_lines[-1].strip()):
                cur_lines.pop()
            cur_items.append((cur_h3, cur_lines))
        cur_h3 = None
        cur_lines = []

    def flush_cat() -> None:
        nonlocal cur_num, cur_cat, cur_items
        flush_h3()
        if cur_cat is not None:
            sections.append((cur_num, cur_cat, cur_items))
        cur_num = None
        cur_cat = None
        cur_items = []

    for raw_line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if _CODE_FENCE_RE.match(raw_line):
            in_fence = not in_fence
            if cur_h3 is not None:
                cur_lines.append(raw_line)
            continue

        if not in_fence:
            h2_match = _H2_RE.match(raw_line)
            if h2_match:
                flush_cat()
                cur_num = int(h2_match.group(1)) if h2_match.group(1) else None
                cur_cat = h2_match.group(2).strip()
                continue
            h3_match = _H3_RE.match(raw_line)
            if h3_match:
                if cur_cat is None:
                    cur_num = None
                    cur_cat = "General"
                flush_h3()
                cur_h3 = h3_match.group(1).strip()
                continue

        if cur_h3 is not None:
            cur_lines.append(raw_line)

    flush_cat()
    return sections


def parse_glossary_md(text: str) -> dict[str, Any]:
    """Parse ``docs/glossary.md`` markdown into structured categories and terms."""
    sections = _parse_sections(text)
    categories: list[dict[str, Any]] = []
    terms: list[dict[str, Any]] = []
    seen_cat_slugs: dict[str, int] = {}
    seen_term_slugs: dict[str, int] = {}

    for idx, (num_opt, cat_title, items) in enumerate(sections, start=1):
        cat_num = num_opt if num_opt is not None else idx
        cat_slug = _unique_slug(slugify(cat_title), seen_cat_slugs)
        cat_term_count = 0

        for heading, body_lines in items:
            body_md = _clean_block_lines(body_lines)
            term_name, aliases = _parse_glossary_heading(heading)
            term_slug = _unique_slug(slugify(term_name), seen_term_slugs)

            details: dict[str, str] = {
                "plain_english": "",
                "where_you_see_it": "",
                "why_it_matters": "",
                "rule_of_thumb": "",
                "dont_confuse_with": "",
            }
            for label, md in _parse_bullet_blocks(body_lines):
                norm_label = re.sub(r"\s+", " ", label.strip().lower()).replace("\u2019", "'")
                key = _GLOSSARY_FIELD_MAP.get(norm_label)
                if key:
                    if details[key]:
                        details[key] = details[key] + "\n" + md
                    else:
                        details[key] = md

            full_def = details["plain_english"] or body_md
            short_def = _make_short_def(details["plain_english"], fallback_md=body_md)

            terms.append({
                "slug": term_slug,
                "term": term_name,
                "heading": heading,
                "aliases": aliases,
                "category": cat_title,
                "category_slug": cat_slug,
                "short_def": short_def,
                "full_def": full_def,
                "body_md": body_md,
                "details": details,
                "see_also": [],
            })
            cat_term_count += 1

        categories.append({
            "number": cat_num,
            "title": cat_title,
            "slug": cat_slug,
            "count": cat_term_count,
        })

    _populate_glossary_see_also(terms)
    return {
        "missing": False,
        "categories": categories,
        "terms": terms,
    }


def _extract_faq_tags(category_slug: str, question: str, answer_md: str) -> list[str]:
    tags: list[str] = []
    seen: set[str] = set()

    def add(tag: str) -> None:
        clean = tag.strip().lower()
        if not clean or clean in seen or len(tags) >= 8:
            return
        seen.add(clean)
        tags.append(clean)

    add(category_slug)

    combined = f"{question}\n{answer_md}"
    for status_match in _HTTP_STATUS_RE.finditer(combined):
        add(status_match.group(1))

    for code_match in _INLINE_CODE_RE.finditer(combined):
        raw = code_match.group(1).strip()
        if not raw:
            continue
        pair_match = _HTTP_STATUS_CODE_PAIR_RE.match(raw)
        if pair_match:
            add(pair_match.group(1))
            continue
        if " " in raw or "\t" in raw:
            continue
        # Skip URLs, long filesystem paths, and placeholders with angle brackets.
        if "<" in raw or ">" in raw or raw.startswith(("http://", "https://")):
            continue
        if "/" in raw and not raw.startswith("/"):
            continue
        candidate = raw.lower().lstrip("-") if raw.startswith("--") else raw.lower()
        # Strip trailing punctuation or parenthetical noise.
        candidate = candidate.strip(",;:()")
        if candidate in {"rw", "ro", "md", "ok"}:
            continue
        if _CLEAN_TAG_RE.match(candidate):
            add(candidate)
        if len(tags) >= 8:
            break

    return tags


def parse_faq_md(text: str) -> dict[str, Any]:
    """Parse ``docs/faq.md`` markdown into structured categories and FAQ entries."""
    sections = _parse_sections(text)
    categories: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    seen_cat_slugs: dict[str, int] = {}
    seen_q_slugs: dict[str, int] = {}

    for idx, (num_opt, cat_title, items) in enumerate(sections, start=1):
        cat_num = num_opt if num_opt is not None else idx
        cat_slug = _unique_slug(slugify(cat_title), seen_cat_slugs)
        cat_entry_count = 0

        for heading, body_lines in items:
            question = _strip_outer_quotes(heading)
            q_slug = _unique_slug(slugify(question, max_len=_FAQ_SLUG_MAX), seen_q_slugs)
            answer_md = _clean_block_lines(body_lines)

            quick_fix = ""
            why_it_happens = ""
            how_to_avoid = ""
            blocks: list[dict[str, str]] = []

            for label, md in _parse_bullet_blocks(body_lines):
                norm_label = re.sub(r"\s+", " ", label.strip().lower())
                kind = _FAQ_KIND_MAP.get(norm_label) or slugify(label)
                blocks.append({
                    "label": label,
                    "kind": kind,
                    "md": md,
                })
                if kind == "quick_fix" and not quick_fix:
                    quick_fix = md
                elif kind == "why_it_happens" and not why_it_happens:
                    why_it_happens = md
                elif kind == "how_to_avoid" and not how_to_avoid:
                    how_to_avoid = md

            entries.append({
                "slug": q_slug,
                "question": question,
                "answer_md": answer_md,
                "quick_fix": quick_fix,
                "why_it_happens": why_it_happens,
                "how_to_avoid": how_to_avoid,
                "blocks": blocks,
                "category": cat_title,
                "category_slug": cat_slug,
                "tags": _extract_faq_tags(cat_slug, question, answer_md),
            })
            cat_entry_count += 1

        categories.append({
            "number": cat_num,
            "title": cat_title,
            "slug": cat_slug,
            "count": cat_entry_count,
        })

    return {
        "missing": False,
        "categories": categories,
        "entries": entries,
    }


def _read_text_safe(path: pathlib.Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _format_utc_iso(ts: float | None = None) -> str:
    if ts is None:
        dt = _datetime.datetime.now(tz=_datetime.timezone.utc)
    else:
        dt = _datetime.datetime.fromtimestamp(ts, tz=_datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def get_guide_content(
    glossary_path: str | pathlib.Path | None = None,
    faq_path: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Return mtime-cached parsed content for ``glossary.md`` and ``faq.md``.

    Never raises when either file is missing or unreadable; returns ``missing: True``
    with empty lists for any unavailable source.
    """
    g_path = pathlib.Path(glossary_path) if glossary_path is not None else DEFAULT_GLOSSARY_PATH
    f_path = pathlib.Path(faq_path) if faq_path is not None else DEFAULT_FAQ_PATH
    cache_key = (_resolve_path_str(g_path), _resolve_path_str(f_path))

    g_sig = _file_sig(g_path)
    f_sig = _file_sig(f_path)

    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached is not None and cached[0] == g_sig and cached[1] == f_sig:
            return copy.deepcopy(cached[2])

    g_text = _read_text_safe(g_path) if g_sig[0] else None
    f_text = _read_text_safe(f_path) if f_sig[0] else None

    if g_text is not None:
        glossary_data = parse_glossary_md(g_text)
    else:
        glossary_data = {"missing": True, "categories": [], "terms": []}

    if f_text is not None:
        faq_data = parse_faq_md(f_text)
    else:
        faq_data = {"missing": True, "categories": [], "entries": []}

    mtimes: list[float] = []
    if g_sig[0] and g_text is not None:
        mtimes.append(g_sig[1] / 1_000_000_000.0)
    if f_sig[0] and f_text is not None:
        mtimes.append(f_sig[1] / 1_000_000_000.0)

    payload: dict[str, Any] = {
        "ok": True,
        "updated_at": _format_utc_iso(max(mtimes) if mtimes else None),
        "glossary": glossary_data,
        "faq": faq_data,
        "counts": {
            "glossary_categories": len(glossary_data["categories"]),
            "glossary_terms": len(glossary_data["terms"]),
            "faq_categories": len(faq_data["categories"]),
            "faq_entries": len(faq_data["entries"]),
        },
    }

    with _CACHE_LOCK:
        _CACHE[cache_key] = (g_sig, f_sig, payload)
        return copy.deepcopy(payload)
