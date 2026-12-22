#!/usr/bin/env python3
"""Role-scoped skill catalog and KV-cache-safe user-side skill hints (wp-36c.4).

Two deterministic layers of the skill-triggering stack, both stdlib-only and
free of any system-prompt mutation:

* **Layer 2 -- role-scoped catalog.** ``skills/<name>/SKILL.md`` frontmatter may
  carry an optional ``roles:`` list (inline YAML ``[den_lead, alpha]`` or
  comma-separated string). A skill with no ``roles:`` stays visible to every
  role (100% backward compatible); one that lists roles is only offered to
  those roles. :func:`load_skill_catalog` reads the canonical ``skills/`` tree,
  :func:`filter_skills_for_role` narrows it for a caller role, and
  ``scripts/sync-skills.py`` validates the same frontmatter fields.

* **Layer 3 -- KV-cache-safe user-side hints.** :func:`build_user_side_skill_hints`
  maps high-value Bead labels / prompt intents deterministically to at most
  ``max_hints`` (default 2) role-visible skills and formats them as compact
  ``[Skill Hint: load <name> (<rel-path>) ...]`` lines. The result is meant to
  be prefixed to the USER-side turn only -- ``mutates_system_prompt`` is
  always ``False`` -- so the system prompt stays byte-stable across turns and
  its prefix KV cache is never broken.

Nothing in here decides tool permissions; it only shapes what the model is
told to load, deterministically and cheaply.
"""

from __future__ import annotations

import pathlib
import re
from typing import Any

__all__ = [
    "VALID_SKILL_ROLES",
    "DEFAULT_MAX_HINTS",
    "parse_skill_frontmatter",
    "parse_role_list",
    "load_skill_catalog",
    "filter_skills_for_role",
    "build_user_side_skill_hints",
]

#: Every role a skill may be scoped to. ``roles:`` frontmatter is validated
#: against this set (``scripts/sync-skills.py``); an omitted field means the
#: skill is visible to all of them.
VALID_SKILL_ROLES = frozenset({"den_lead", "alpha", "beta", "pup", "reviewer"})

#: Hard cap on user-side hints per turn unless a caller asks for fewer.
DEFAULT_MAX_HINTS = 2

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent.parent
DEFAULT_SKILLS_DIR = REPO_ROOT / "skills"

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---(?:\n|\Z)", re.DOTALL)
_BLOCK_SCALAR_MARKERS = frozenset({">", ">-", "|", "|-"})
_KEY_RE = re.compile(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$")
_LIST_ITEM_RE = re.compile(r"^\s*-\s+(\S.*?)\s*$")


# ---------------------------------------------------------------------------
# Frontmatter parsing (minimal YAML subset: scalars, block scalars, lists)
# ---------------------------------------------------------------------------


def _strip_quotes(val: str) -> str:
    text = str(val or "").strip()
    if len(text) >= 2 and ((text[0] == text[-1] == '"') or (text[0] == text[-1] == "'")):
        text = text[1:-1]
    return text


def _parse_frontmatter_fields(text: str) -> dict[str, str]:
    """Parse the ``--- ... ---`` block into raw string fields (no external deps).

    Mirrors ``scripts/sync-skills.py::_parse_frontmatter`` -- including its
    ``>`` / ``|-`` block-scalar handling -- plus block-style lists (a key with
    an empty inline value followed by ``- item`` lines), so both readers see
    the same value for the same frontmatter.
    """
    m = _FRONTMATTER_RE.match(str(text or ""))
    if not m:
        return {}
    fields: dict[str, str] = {}
    lines = m.group(1).splitlines()
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        m_key = _KEY_RE.match(line)
        if not m_key:
            i += 1
            continue
        key = m_key.group(1).strip().lower()
        val = m_key.group(2).strip()
        if val in _BLOCK_SCALAR_MARKERS:
            collected: list[str] = []
            i += 1
            while i < n and (
                lines[i].startswith(" ") or lines[i].startswith("\t") or not lines[i].strip()
            ):
                collected.append(lines[i].strip())
                i += 1
            fields[key] = " ".join(part for part in collected if part).strip()
            continue
        if not val:
            # Block-style list: consecutive "- item" lines belong to this key.
            items: list[str] = []
            j = i + 1
            while j < n:
                m_item = _LIST_ITEM_RE.match(lines[j])
                if not m_item:
                    break
                items.append(m_item.group(1))
                j += 1
            if items:
                fields[key] = ", ".join(items)
                i = j
                continue
        fields[key] = _strip_quotes(val)
        i += 1
    return fields


def parse_role_list(value: Any) -> list[str]:
    """Normalize role/tier values into cleaned lowercase tokens.

    Accepts an inline YAML list (``"[den_lead, alpha]"`` or a real list), a
    comma-separated string, or a single value. Empty/None yields ``[]``.
    """
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        if raw.startswith("[") and raw.endswith("]"):
            raw = raw[1:-1]
        parts: list[Any] = raw.split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        parts = list(value)
    else:
        parts = [value]
    tokens: list[str] = []
    for part in parts:
        token = _strip_quotes(str(part)).strip().lower()
        if token:
            tokens.append(token)
    return tokens


def parse_skill_frontmatter(text: str) -> dict[str, Any]:
    """Parse a SKILL.md's frontmatter into ``name`` / ``description`` / ``roles`` / ``tiers``.

    ``roles`` omitted (or empty) defaults to ALL of :data:`VALID_SKILL_ROLES`
    (sorted, deterministic) so every existing skill keeps its current
    every-role visibility. ``tiers`` omitted defaults to ``[]`` (free-form
    metadata; not whitelisted). Missing frontmatter yields empty name and
    description with the same roles default.
    """
    fields = _parse_frontmatter_fields(str(text or ""))
    roles = parse_role_list(fields.get("roles"))
    tiers = parse_role_list(fields.get("tiers"))
    if not roles:
        roles = sorted(VALID_SKILL_ROLES)
    return {
        "name": str(fields.get("name") or "").strip(),
        "description": str(fields.get("description") or "").strip(),
        "roles": roles,
        "tiers": tiers,
    }


# ---------------------------------------------------------------------------
# Layer 2: catalog loading and role filtering
# ---------------------------------------------------------------------------


def _resolve_skills_dir(skills_dir: pathlib.Path | str | None) -> pathlib.Path:
    if skills_dir is not None and str(skills_dir).strip():
        try:
            return pathlib.Path(str(skills_dir)).expanduser()
        except (OSError, ValueError):
            pass
    return DEFAULT_SKILLS_DIR


def load_skill_catalog(skills_dir: pathlib.Path | str | None = None) -> list[dict[str, Any]]:
    """Load every ``skills/<name>/SKILL.md`` under ``skills_dir`` (default: repo ``skills/``).

    Each entry is a dict with ``name`` (frontmatter name, falling back to the
    directory name), ``description``, ``roles``, ``tiers``, ``dir`` (absolute
    path) and ``path`` -- the canonical repo-relative reference
    ``skills/<dir>/SKILL.md`` used in hint text. Unreadable directories and
    files are skipped silently; the catalog never raises.
    """
    root = _resolve_skills_dir(skills_dir)
    catalog: list[dict[str, Any]] = []
    try:
        candidates = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return catalog
    for entry_dir in candidates:
        try:
            if not entry_dir.is_dir() or entry_dir.name.startswith("."):
                continue
            skill_md = entry_dir / "SKILL.md"
            if not skill_md.is_file():
                continue
            raw = skill_md.read_bytes()
        except OSError:
            continue
        if raw.startswith(b"\xef\xbb\xbf"):
            raw = raw[3:]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("utf-8", errors="replace")
        normalized = text.replace("\r\n", "\n").lstrip("\ufeff")
        fm = parse_skill_frontmatter(normalized)
        catalog.append(
            {
                "name": fm["name"] or entry_dir.name,
                "description": fm["description"],
                "roles": list(fm["roles"]),
                "tiers": list(fm["tiers"]),
                "path": f"skills/{entry_dir.name}/SKILL.md",
                "dir": entry_dir,
            }
        )
    return catalog


def filter_skills_for_role(
    role: str,
    *,
    skills_dir: pathlib.Path | str | None = None,
    catalog: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The catalog entries ``role`` may be offered.

    Keeps only skills whose ``roles`` include the normalized ``role``; an
    entry with no ``roles`` (or an empty list) is visible to every role. An
    unknown or empty ``role`` falls back cleanly to the FULL catalog, and a
    pre-loaded ``catalog`` (else ``skills_dir``) is used when given. Never
    raises: unexpected input yields ``[]``.
    """
    try:
        entries = catalog if isinstance(catalog, list) else load_skill_catalog(skills_dir)
        normalized = str(role or "").strip().lower()
        if not normalized or normalized not in VALID_SKILL_ROLES:
            return list(entries)
        visible: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            roles = entry.get("roles")
            if not isinstance(roles, (list, tuple, set, frozenset)) or not roles:
                visible.append(entry)  # omitted -> visible to every role
                continue
            if normalized in {str(r).strip().lower() for r in roles}:
                visible.append(entry)
        return visible
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Layer 3: deterministic, KV-cache-safe user-side hints
# ---------------------------------------------------------------------------

#: Ordered deterministic trigger map: (skill name, keywords, short reason).
#: A skill only fires when it is visible to the caller's role (Layer 2); the
#: first groups in this order win when the ``max_hints`` cap truncates.
_HINT_TRIGGER_MAP: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("ui-ux-deep-dive", ("ui", "ux", "design", "css", "theme", "mockup"), "UI/UX/design intent"),
    ("release-blog", ("blog", "release", "wiki"), "release/blog/wiki intent"),
    ("retro", ("retro", "audit", "harness-retro"), "retro/audit intent"),
    ("faq", ("faq",), "FAQ intent"),
    ("glossary", ("glossary",), "glossary/terminology intent"),
    ("project-bridge", ("bridge", "cross-project"), "cross-project bridge intent"),
    ("task-recovery", ("recovery", "drop", "watchdog"), "task recovery/watchdog intent"),
    ("delegate-worker", ("delegate", "pup"), "delegation/pup intent"),
)


def _label_tokens(label: str) -> set[str]:
    return {tok for tok in re.split(r"[^a-z0-9]+", str(label or "").strip().lower()) if tok}


def _keyword_matches(keyword: str, labels: list[str], prompt_text: str) -> bool:
    """True when ``keyword`` hits a Bead label (whole or token) or the prompt text."""
    kw = str(keyword or "").strip().lower()
    if not kw:
        return False
    for label in labels:
        norm = str(label or "").strip().lower()
        if not norm:
            continue
        if norm == kw or kw in _label_tokens(norm):
            return True
    if prompt_text:
        try:
            if re.search(r"\b" + re.escape(kw) + r"\b", prompt_text, re.IGNORECASE):
                return True
        except re.error:
            return False
    return False


def _normalize_labels(bead_labels: Any) -> list[str]:
    if bead_labels is None:
        return []
    if isinstance(bead_labels, str):
        return [bead_labels]
    if isinstance(bead_labels, (list, tuple, set, frozenset)):
        return [str(item) for item in bead_labels]
    try:
        return [str(item) for item in bead_labels]
    except TypeError:
        return []


def build_user_side_skill_hints(
    role: str,
    *,
    bead_labels: Any = (),
    prompt_text: str = "",
    max_hints: int = DEFAULT_MAX_HINTS,
    skills_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Deterministic, role-scoped skill hints for USER-side prompt prefixing.

    Filters the catalog by ``role`` first (a ``pup`` is never offered
    ``project-bridge`` / ``release-blog``), then maps high-value Bead labels
    and prompt intents through :data:`_HINT_TRIGGER_MAP` in fixed order,
    capped at ``max_hints`` (default 2). Returns::

        {"skills": [entry, ...], "hint_text": "...", "mutates_system_prompt": False}

    ``hint_text`` is zero, one or two compact lines of the form
    ``[Skill Hint: load <name> (<rel-path>) - <reason>: <triggers>]``, meant
    to be prefixed to the user-side turn content only. ``mutates_system_prompt``
    is always ``False``: the system prompt stays byte-stable across turns, so
    its prefix KV cache is never broken by hint churn. Never raises.
    """
    try:
        try:
            cap = int(max_hints)
        except (TypeError, ValueError):
            cap = DEFAULT_MAX_HINTS
        if cap < 0:
            cap = 0
        labels = _normalize_labels(bead_labels)
        catalog = load_skill_catalog(skills_dir)
        visible = filter_skills_for_role(role, catalog=catalog)
        by_name: dict[str, dict[str, Any]] = {}
        for entry in visible:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip().lower()
            if name and name not in by_name:
                by_name[name] = entry
        prompt = str(prompt_text or "")

        picked: list[tuple[dict[str, Any], str, list[str]]] = []
        for skill_name, keywords, reason in _HINT_TRIGGER_MAP:
            if len(picked) >= cap:
                break
            entry = by_name.get(skill_name)
            if entry is None:
                continue  # role-scoped out: never offered, never consumes the cap
            hits = [kw for kw in keywords if _keyword_matches(kw, labels, prompt)]
            if not hits:
                continue
            picked.append((entry, reason, hits))

        lines = [
            f"[Skill Hint: load {entry.get('name')} ({entry.get('path')}) "
            f"- {reason}: {', '.join(hits)}]"
            for entry, reason, hits in picked
        ]
        return {
            "skills": [dict(entry) for entry, _reason, _hits in picked],
            "hint_text": "\n".join(lines),
            "mutates_system_prompt": False,
        }
    except Exception:
        return {"skills": [], "hint_text": "", "mutates_system_prompt": False}