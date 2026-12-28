#!/usr/bin/env python3
"""Cross-provider skill validator and synchronizer for WolfePack.

Solves the multi-provider skill discovery gap once and for all by treating
``<wolfepack>/skills/<name>/`` as the single canonical source of truth and
syncing validated skills (plus the Antigravity plugin manifest & standing
rules) to every active agent runtime on the machine:

- Claude Code (and CCR / Basalt / vLLM via Claude CLI): ``~/.claude/skills/<name>/``
- Antigravity (``agy`` / Neon / Gemini):         ``~/.gemini/config/plugins/wolfepack/``
- Codex CLI (``codex`` / OpenAI):                ``~/.codex/skills/<name>/`` (auto when ``~/.codex`` exists)

The canonical standing rules (``templates/antigravity-plugin-AGENTS.md``,
rendered through ``_render_text``) fan out to **all three** providers:

- Claude Code:   ``~/.claude/rules/wolfepack-standing-rules.md``
- Antigravity:   ``~/.gemini/config/plugins/wolfepack/rules/AGENTS.md``
- Codex CLI:     managed marker block inside ``~/.codex/AGENTS.md``, plus the
                  dedicated Profile V2 file ``~/.codex/wolfeden.config.toml``
                  (wp-36c.9: CLAUDE.md project-doc fallback + 128 KiB cap, so
                  headless ``codex exec -p wolfeden`` launches read CLAUDE.md
                  without ever touching ``~/.codex/config.toml``)

Usage:
    python scripts/sync-skills.py                 # Sync all skills to all detected providers
    python scripts/sync-skills.py --check         # Validate + verify zero drift (exit 1 on drift)
    python scripts/sync-skills.py --dry-run       # Preview planned writes without touching disk
    python scripts/sync-skills.py --skill foo     # Sync or check a single skill
    python scripts/sync-skills.py --targets claude,antigravity,codex
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_DIR = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_DIR / "skills"
VERSION_PATH = REPO_DIR / "VERSION"
# Canonical all-provider standing-rules template (filename kept for backwards compatibility).
AGY_RULES_TEMPLATE = REPO_DIR / "templates" / "antigravity-plugin-AGENTS.md"

# Markers delimit the standing-rules block managed inside ``~/.codex/AGENTS.md``
# so user notes in that file are preserved untouched (see ``memory_store.py``).
STANDING_RULES_MARKER_START = "<!-- WOLFE_STANDING_RULES_START -->"
STANDING_RULES_MARKER_END = "<!-- WOLFE_STANDING_RULES_END -->"

# wp-36c.9: the dedicated Codex Profile V2 file for headless WolfeDen launches,
# synced as a managed TOML comment block inside ``~/.codex/wolfeden.config.toml``.
# ``~/.codex/config.toml`` (the user's interactive config) is never touched.
# Headless launches select it with ``-p wolfeden`` (providers.py / server.py);
# user-defined managed keys outside the block or invalid TOML cause the sync
# to leave the file untouched (status ``skipped_user_defined``).
CODEX_PROFILE_NAME = "wolfeden"
CODEX_PROFILE_FILENAME = f"{CODEX_PROFILE_NAME}.config.toml"
CODEX_PROFILE_MANAGED_KEYS = (
    "project_doc_fallback_filenames",
    "project_doc_max_bytes",
)
CODEX_PROFILE_MARKER_START = "# WOLFE_CODEX_PROFILE_START (managed by wolfepack sync-skills.py)"
CODEX_PROFILE_MARKER_END = "# WOLFE_CODEX_PROFILE_END"

VALID_TARGETS = ("claude", "antigravity", "codex")
# Skills retired from the canonical repo: a full sync prunes their stale copies
# from every provider target (see the pruning block in ``sync_skills``).
RETIRED_SKILLS: tuple[str, ...] = ("trello-card", "trello-dispatch")
# wp-4y0.46: helper scripts bundled into the synced skill trees, so every
# provider target (Claude / Antigravity / Codex) carries a working
# provisioning copy next to the SKILL.md that documents it. Values are
# repo-relative source paths; the rendered copy lands flat inside the
# skill directory (regenerated on every sync, so it can never drift).
_BUNDLED_HELPER_SCRIPTS: dict[str, str] = {
    "source-index": "scripts/source-index.py",
}
KEBAB_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
PLUGIN_ID_RE = re.compile(
    r"^(?:"
    r"(?:core|local)\.[a-z0-9]+(?:-[a-z0-9]+)*"
    r"|community\.[a-z0-9]+(?:-[a-z0-9]+)*\.[a-z0-9]+(?:-[a-z0-9]+)*"
    r")$"
)
PLUGIN_SKILL_ID_RE = re.compile(
    r"^(?P<plugin_id>"
    r"(?:core|local)\.[a-z0-9]+(?:-[a-z0-9]+)*"
    r"|community\.[a-z0-9]+(?:-[a-z0-9]+)*\.[a-z0-9]+(?:-[a-z0-9]+)*"
    r"):(?P<skill_name>[a-z0-9]+(?:-[a-z0-9]+)*)$"
)
FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---(?:\n|\Z)", re.DOTALL)
TEXT_EXTS = {
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".py", ".sh", ".ps1", ".js", ".ts",
}

# wp-36c.4: role-scoped skill frontmatter. ``packages/wolfeden/skill_catalog.py``
# is the single source of truth for the valid role names; the mirror below only
# keeps validation working if that module is ever unavailable.
WOLFEDEN_DIR = REPO_DIR / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
try:
    import skill_catalog as _skill_catalog
except Exception:  # pragma: no cover - validation falls back to the mirror set
    _skill_catalog = None

_VALID_SKILL_ROLES = frozenset(getattr(_skill_catalog, "VALID_SKILL_ROLES", None) or ()) or frozenset(
    {"den_lead", "alpha", "beta", "pup", "reviewer"}
)

# Generic ``<wolfepack-path>`` rendering patterns (see ``_render_text``).
# Order matters: Windows-backslash subpaths first, then the bare /
# forward-slash placeholder, then legacy hardcoded-checkout fallbacks for
# older or external templates. The negative lookahead on the legacy-root
# patterns keeps sibling checkouts such as ``C:/code/wolfepack-wt/<branch>``
# untouched.
_WOLFEPACK_BACKSLASH_RE = re.compile(r"<wolfepack-path>\\([^\s\"'`<>|]+)")
_LEGACY_BACKSLASH_SUBPATH_RE = re.compile(r"(?i)C:\\code\\wolfepack\\([^\s\"'`<>|]+)")
_LEGACY_BACKSLASH_ROOT_RE = re.compile(r"(?i)C:\\code\\wolfepack(?![A-Za-z0-9_.-])")
_LEGACY_POSIX_ROOT_RE = re.compile(r"(?i)C:/code/wolfepack(?![A-Za-z0-9_.-])")


def _read_version(repo_dir: Path) -> str:
    vpath = repo_dir / "VERSION"
    if vpath.is_file():
        val = vpath.read_text(encoding="utf-8").strip()
        if val:
            return val
    return "1.0.0"


def _parse_frontmatter(text: str) -> dict[str, str]:
    """Parse minimal YAML frontmatter fields (`name`, `description`) without external deps."""
    m = FRONTMATTER_RE.match(text)
    if not m:
        return {}
    block = m.group(1)
    fields: dict[str, str] = {}
    lines = block.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        m_key = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not m_key:
            i += 1
            continue
        key = m_key.group(1).strip().lower()
        val = m_key.group(2).strip()
        if val in (">", ">-", "|", "|-"):
            collected: list[str] = []
            i += 1
            while i < len(lines) and (lines[i].startswith(" ") or lines[i].startswith("\t") or not lines[i].strip()):
                collected.append(lines[i].strip())
                i += 1
            fields[key] = " ".join(part for part in collected if part).strip()
            continue
        if not val:
            # wp-36c.4: block-style list ("key:" followed by "- item" lines) so
            # ``roles`` / ``tiers`` written as YAML lists are seen exactly like
            # the inline ``[a, b]`` form by the validator below.
            items: list[str] = []
            j = i + 1
            while j < len(lines) and re.match(r"^\s*-\s+\S", lines[j]):
                items.append(re.sub(r"^\s*-\s+", "", lines[j]).strip())
                j += 1
            if items:
                fields[key] = ", ".join(items)
                i = j
                continue
        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
            val = val[1:-1]
        fields[key] = val.strip()
        i += 1
    return fields


def parse_plugin_skill_id(skill_id: str) -> tuple[str, str] | None:
    """Parse a plugin-namespaced skill ID (``<plugin_id>:<skill-name>``), or ``None`` if invalid."""
    if not isinstance(skill_id, str):
        return None
    m = PLUGIN_SKILL_ID_RE.match(skill_id)
    if not m:
        return None
    return m.group("plugin_id"), m.group("skill_name")


def validate_plugin_skill_id(skill_id: str, expected_plugin_id: str | None = None) -> list[str]:
    """Validate a plugin-namespaced ``<plugin_id>:<skill-name>`` identifier."""
    parsed = parse_plugin_skill_id(skill_id)
    if parsed is None:
        return [
            f"{skill_id}: plugin skill ID must be '<plugin_id>:<kebab-name>' "
            "(core.<slug>, local.<slug>, or community.<author>.<slug>)"
        ]
    plugin_id, _skill_name = parsed
    if expected_plugin_id is not None and plugin_id != expected_plugin_id:
        return [
            f"{skill_id}: plugin prefix '{plugin_id}' does not match expected plugin '{expected_plugin_id}'"
        ]
    return []


def validate_plugin_skill_dir(skill_dir: Path, plugin_id: str) -> list[str]:
    """Validate a plugin skill directory whose frontmatter ``name`` is ``<plugin_id>:<skill-name>``."""
    errors: list[str] = []
    if not PLUGIN_ID_RE.match(plugin_id):
        errors.append(f"{plugin_id}: invalid plugin ID namespace")
        return errors

    name = skill_dir.name
    if not KEBAB_RE.match(name):
        errors.append(f"{name}: plugin skill directory name must be lowercase kebab-case (a-z, 0-9, hyphens)")

    expected_skill_id = f"{plugin_id}:{name}"
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        errors.append(f"{expected_skill_id}: missing required SKILL.md")
        return errors

    raw_bytes = skill_md.read_bytes()
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        errors.append(f"{expected_skill_id}/SKILL.md: contains UTF-8 BOM (must be UTF-8 without BOM)")
    if b"\r\n" in raw_bytes:
        errors.append(f"{expected_skill_id}/SKILL.md: contains CRLF line endings (must use LF)")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"{expected_skill_id}/SKILL.md: invalid UTF-8 ({exc})")
        return errors

    normalized = text.lstrip("\ufeff").replace("\r\n", "\n")
    fm = _parse_frontmatter(normalized)
    if not fm:
        errors.append(f"{expected_skill_id}/SKILL.md: missing YAML frontmatter (--- ... ---)")
        return errors

    fm_name = fm.get("name", "")
    fm_desc = fm.get("description", "")
    if not fm_name:
        errors.append(f"{expected_skill_id}/SKILL.md: frontmatter missing required 'name'")
    elif fm_name != expected_skill_id:
        errors.append(
            f"{expected_skill_id}/SKILL.md: frontmatter name '{fm_name}' does not match '{expected_skill_id}'"
        )
    if not fm_desc:
        errors.append(f"{expected_skill_id}/SKILL.md: frontmatter missing required 'description'")
    errors.extend(_validate_optional_role_fields(expected_skill_id, fm))
    return errors


def _parse_role_tokens(raw: str) -> list[str]:
    """Split an inline YAML list (``[a, b]``) or comma-separated string into lowercase tokens."""
    text = str(raw or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    tokens: list[str] = []
    for part in text.split(","):
        tok = part.strip().strip("'\"").strip().lower()
        if tok:
            tokens.append(tok)
    return tokens


def _validate_optional_role_fields(label: str, fm: dict[str, str]) -> list[str]:
    """Validate the optional wp-36c.4 ``roles:`` frontmatter field.

    ``roles`` is optional and 100% backward compatible when omitted (the skill
    simply stays visible to every role). When it carries tokens -- inline
    ``[den_lead, alpha]`` or comma-separated -- each token must be a known
    ``VALID_SKILL_ROLES`` name. ``tiers`` is free-form metadata and is
    deliberately not whitelisted here.
    """
    errors: list[str] = []
    roles = _parse_role_tokens(str(fm.get("roles") or ""))
    if not roles:
        return errors
    unknown = [role for role in roles if role not in _VALID_SKILL_ROLES]
    if unknown:
        errors.append(
            f"{label}/SKILL.md: unknown role(s) {unknown} in 'roles' "
            f"(valid roles: {', '.join(sorted(_VALID_SKILL_ROLES))})"
        )
    return errors


def validate_skill_dir(skill_dir: Path) -> list[str]:
    """Return a list of validation errors for a canonical skill directory (empty if valid)."""
    errors: list[str] = []
    name = skill_dir.name
    if not KEBAB_RE.match(name):
        errors.append(f"{name}: directory name must be lowercase kebab-case (a-z, 0-9, hyphens)")

    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        errors.append(f"{name}: missing required SKILL.md")
        return errors

    raw_bytes = skill_md.read_bytes()
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        errors.append(f"{name}/SKILL.md: contains UTF-8 BOM (must be UTF-8 without BOM)")
    if b"\r\n" in raw_bytes:
        errors.append(f"{name}/SKILL.md: contains CRLF line endings (must use LF)")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        errors.append(f"{name}/SKILL.md: invalid UTF-8 ({exc})")
        return errors

    normalized = text.lstrip("\ufeff").replace("\r\n", "\n")
    fm = _parse_frontmatter(normalized)
    if not fm:
        errors.append(f"{name}/SKILL.md: missing YAML frontmatter (--- ... ---)")
        return errors

    fm_name = fm.get("name", "")
    fm_desc = fm.get("description", "")
    if not fm_name:
        errors.append(f"{name}/SKILL.md: frontmatter missing required 'name'")
    elif fm_name != name:
        errors.append(f"{name}/SKILL.md: frontmatter name '{fm_name}' does not match folder '{name}'")
    if not fm_desc:
        errors.append(f"{name}/SKILL.md: frontmatter missing required 'description'")
    errors.extend(_validate_optional_role_fields(name, fm))
    return errors


def _render_text(text: str, repo_dir: Path) -> str:
    """Substitute `<wolfepack-path>` placeholders and legacy checkout literals.

    Generic across every skill and template: any ``<wolfepack-path>``
    occurrence (bare, forward-slash, or Windows-backslash form) resolves
    against ``repo_dir``, so new skills and tools never need a special case
    here. Legacy hardcoded ``C:\\code\\wolfepack`` literals (older templates
    or external packs) fall back to the same checkout. Sibling checkouts
    such as ``C:/code/wolfepack-wt/<branch>`` are never rewritten: the
    legacy-root patterns carry a negative lookahead that rejects a following
    path character, and the backslash pattern only matches the literal
    ``<wolfepack-path>`` token.
    """
    resolved = Path(repo_dir).resolve()
    posix_repo = resolved.as_posix()
    native_repo = str(resolved)

    out = text.replace("\r\n", "\n")

    def _join_native(match: re.Match[str]) -> str:
        # Function replacements keep backslashes in the rendered path
        # literal: a plain string replacement would treat ``\1`` / ``\g<...>``
        # inside the replacement as regex escapes.
        parts = [part for part in match.group(1).split("\\") if part]
        return str(resolved.joinpath(*parts))

    out = _WOLFEPACK_BACKSLASH_RE.sub(_join_native, out)
    out = out.replace("<wolfepack-path>", posix_repo)
    out = _LEGACY_BACKSLASH_SUBPATH_RE.sub(_join_native, out)
    out = _LEGACY_BACKSLASH_ROOT_RE.sub(lambda _m: native_repo, out)
    out = _LEGACY_POSIX_ROOT_RE.sub(lambda _m: posix_repo, out)
    return out


def resolve_canonical_repo_root(repo_dir: Path) -> Path:
    """Return the canonical main checkout root for ``repo_dir``.

    Rendered skill and rules paths must point at one stable checkout. When
    ``repo_dir`` is a linked git worktree, ``git rev-parse --git-common-dir``
    resolves to the main checkout's ``.git`` directory and its parent is the
    canonical root. Outside git (plain directories, temp dirs, separate
    git-dir layouts) ``repo_dir`` itself is returned unchanged.
    """
    resolved = Path(repo_dir).resolve()
    # In a main checkout ``.git`` is a directory; in a linked worktree it is a
    # file containing ``gitdir: ...``. ``.exists()`` is True for both, while a
    # non-git directory (including a temp dir nested inside an enclosing repo)
    # has no ``.git`` entry at all and is returned as-is.
    if not (resolved / ".git").exists():
        return resolved
    try:
        run_kw: dict = {
            "capture_output": True,
            "text": True,
            "check": False,
            "timeout": 5,
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(
            ["git", "-C", str(resolved), "rev-parse", "--git-common-dir"],
            **run_kw,
        )
    except (OSError, subprocess.SubprocessError):
        return resolved
    if proc.returncode == 0:
        raw = proc.stdout.strip()
        if raw:
            common = Path(raw)
            if not common.is_absolute():
                common = (resolved / common).resolve()
            else:
                common = common.resolve()
            if common.name == ".git" and common.parent.is_dir():
                return common.parent
    return resolved


def render_skill_files(skill_dir: Path, repo_dir: Path, *, render_repo_dir: Path | None = None) -> dict[str, bytes]:
    """Return `{rel_posix_path: rendered_bytes}` for all files in a skill directory.

    Source files are read from ``repo_dir``; rendered ``<wolfepack-path>``
    substitutions point at ``render_repo_dir`` when given, else at the
    canonical main checkout root (see :func:`resolve_canonical_repo_root`).
    """
    target_repo = (
        Path(render_repo_dir).resolve()
        if render_repo_dir is not None
        else resolve_canonical_repo_root(repo_dir)
    )
    rendered: dict[str, bytes] = {}
    for item in sorted(skill_dir.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(skill_dir).as_posix()
        # Skip hidden backup files if any exist in a dirty checkout.
        if any(part.startswith(".") or ".bak-" in part for part in item.relative_to(skill_dir).parts):
            continue
        raw = item.read_bytes()
        if item.suffix.lower() in TEXT_EXTS:
            try:
                txt = raw.decode("utf-8")
                raw = _render_text(txt, target_repo).encode("utf-8")
            except UnicodeDecodeError:
                pass
        rendered[rel] = raw
    return rendered


def _read_existing_tree(target_dir: Path) -> dict[str, bytes]:
    if not target_dir.is_dir():
        return {}
    out: dict[str, bytes] = {}
    for item in sorted(target_dir.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(target_dir).as_posix()
        if ".bak-" in rel:
            continue
        out[rel] = item.read_bytes()
    return out


def _tree_digest(file_map: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for rel in sorted(file_map.keys()):
        h.update(rel.encode("utf-8"))
        h.update(b"\x00")
        h.update(hashlib.sha256(file_map[rel]).digest())
        h.update(b"\n")
    return h.hexdigest()


def _write_file_map(target_dir: Path, file_map: dict[str, bytes]) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    for rel, content in sorted(file_map.items()):
        dst = target_dir / Path(rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(content)


def _sync_tree(
    desired: dict[str, bytes],
    target_dir: Path,
    backup_root: Path | None,
    backup_name: str,
    stamp: str,
    dry_run: bool,
    check_only: bool,
) -> dict[str, Any]:
    exists = target_dir.is_dir()
    if exists:
        existing = _read_existing_tree(target_dir)
        if _tree_digest(existing) == _tree_digest(desired):
            return {"status": "up_to_date", "path": str(target_dir)}
        if check_only:
            return {"status": "drifted", "path": str(target_dir)}
        if dry_run:
            return {"status": "would_update", "path": str(target_dir)}
        backup_path = ""
        if backup_root is not None:
            bdir = backup_root / f"skills-backup-{stamp}" / backup_name
            bdir.parent.mkdir(parents=True, exist_ok=True)
            if bdir.exists():
                shutil.rmtree(bdir)
            shutil.move(str(target_dir), str(bdir))
            backup_path = str(bdir)
        else:
            shutil.rmtree(target_dir)
        _write_file_map(target_dir, desired)
        res: dict[str, Any] = {"status": "updated", "path": str(target_dir)}
        if backup_path:
            res["backup"] = backup_path
        return res

    if check_only:
        return {"status": "missing", "path": str(target_dir)}
    if dry_run:
        return {"status": "would_install", "path": str(target_dir)}
    _write_file_map(target_dir, desired)
    return {"status": "installed", "path": str(target_dir)}


def _atomic_write_bytes(dst: Path, content: bytes) -> None:
    """Atomically write bytes to ``dst`` via a sibling temp file + ``os.replace``."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(content)
        os.replace(tmp, dst)
    except BaseException:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _sync_single_file(
    desired_bytes: bytes,
    dst: Path,
    dry_run: bool,
    check_only: bool,
) -> dict[str, Any]:
    if dst.is_file():
        if dst.read_bytes() == desired_bytes:
            return {"status": "up_to_date", "path": str(dst)}
        if check_only:
            return {"status": "drifted", "path": str(dst)}
        if dry_run:
            return {"status": "would_update", "path": str(dst)}
        _atomic_write_bytes(dst, desired_bytes)
        return {"status": "updated", "path": str(dst)}

    if check_only:
        return {"status": "missing", "path": str(dst)}
    if dry_run:
        return {"status": "would_install", "path": str(dst)}
    _atomic_write_bytes(dst, desired_bytes)
    return {"status": "installed", "path": str(dst)}


def _normalize_text(text: str) -> str:
    """Strip a UTF-8 BOM, force LF endings, and guarantee one trailing newline."""
    if not isinstance(text, str):
        return ""
    norm = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if norm and not norm.endswith("\n"):
        norm += "\n"
    return norm


def _extract_managed_block(existing: str, start_marker: str, end_marker: str) -> str | None:
    """Return the body between ``start_marker`` and ``end_marker`` (``None`` if absent)."""
    pattern = re.compile(
        re.escape(start_marker) + r"\n(.*?)\n" + re.escape(end_marker),
        re.DOTALL,
    )
    m = pattern.search(existing)
    return m.group(1) if m else None


def _upsert_managed_block(existing: str, block_body: str, start_marker: str, end_marker: str) -> str:
    """Replace the managed block in ``existing`` (or append it), preserving user content.

    Also repairs an orphaned ``start_marker`` (missing ``end_marker``) in place,
    stopping before any other ``<!-- WOLFE_`` managed marker so sibling blocks
    such as ``WOLFE_MEMORY`` are never consumed.
    """
    wrapped = f"{start_marker}\n{block_body.rstrip()}\n{end_marker}\n"
    pattern = re.compile(
        re.escape(start_marker) + r".*?" + re.escape(end_marker) + r"\n?",
        re.DOTALL,
    )
    norm_existing = _normalize_text(existing)
    if pattern.search(norm_existing):
        # A replacement *function* keeps backslashes in Windows paths literal:
        # a plain string replacement would treat ``\U`` / ``\1`` as escapes.
        return pattern.sub(lambda _m: wrapped, norm_existing, count=1)
    if start_marker in norm_existing:
        # Orphaned start marker with no matching end marker: replace up to the
        # next WolfePack managed marker (if any) or EOF.
        orphan_pat = re.compile(
            re.escape(start_marker) + r".*?(?=(?:\n<!-- WOLFE_)|\Z)",
            re.DOTALL,
        )
        return orphan_pat.sub(lambda _m: wrapped.rstrip("\n"), norm_existing, count=1)
    if not norm_existing.strip():
        return wrapped
    return norm_existing.rstrip() + "\n\n" + wrapped


def _sync_managed_block_file(
    desired_body: str,
    dst: Path,
    *,
    start_marker: str,
    end_marker: str,
    dry_run: bool,
    check_only: bool,
) -> dict[str, Any]:
    """Sync ``desired_body`` into the managed block of ``dst`` atomically.

    Preserves user content and sibling managed blocks while normalizing BOM and
    CRLF line endings to UTF-8 LF when writing.
    """
    desired_norm = _normalize_text(desired_body).rstrip()
    if dst.is_file():
        existing = dst.read_text(encoding="utf-8")
        norm_existing = _normalize_text(existing)
        existing_block = _extract_managed_block(norm_existing, start_marker, end_marker)
        if existing_block is not None and existing_block.rstrip() == desired_norm:
            return {"status": "up_to_date", "path": str(dst)}
        if check_only:
            has_orphan = existing_block is None and start_marker in norm_existing
            return {"status": "drifted" if (existing_block is not None or has_orphan) else "missing", "path": str(dst)}
        if dry_run:
            return {"status": "would_update", "path": str(dst)}
        updated = _upsert_managed_block(existing, desired_norm, start_marker, end_marker)
        _atomic_write_bytes(dst, updated.encode("utf-8"))
        return {"status": "updated", "path": str(dst)}

    if check_only:
        return {"status": "missing", "path": str(dst)}
    if dry_run:
        return {"status": "would_install", "path": str(dst)}
    updated = _upsert_managed_block("", desired_norm, start_marker, end_marker)
    _atomic_write_bytes(dst, updated.encode("utf-8"))
    return {"status": "installed", "path": str(dst)}


def _build_codex_profile_body() -> str:
    """The managed top-level Profile V2 TOML body for ``wolfeden.config.toml`` (wp-36c.9).

    ``codex-cli 0.179.0`` reads ``-p wolfeden`` from
    ``<CODEX_HOME>/wolfeden.config.toml`` (Config Profile V2) rather than legacy
    ``[profiles.wolfeden]`` in ``config.toml``. ``project_doc_fallback_filenames``
    makes codex fall back to ``CLAUDE.md`` when a project has no ``AGENTS.md``;
    ``project_doc_max_bytes`` raises the project-doc read cap to 128 KiB so a
    large CLAUDE.md is read in full.
    """
    return (
        'project_doc_fallback_filenames = ["CLAUDE.md"]\n'
        "project_doc_max_bytes = 131072\n"
    )


def _strip_codex_profile_block(existing: str) -> str:
    """Return ``existing`` with any managed codex-profile block removed."""
    norm = _normalize_text(existing)
    start = norm.find(CODEX_PROFILE_MARKER_START)
    if start != -1:
        end = norm.find(CODEX_PROFILE_MARKER_END, start)
        norm = norm[:start] + (norm[end + len(CODEX_PROFILE_MARKER_END):] if end != -1 else "")
    return norm


def _parse_toml_or_none(text: str) -> dict[str, Any] | None:
    """Parse TOML via stdlib ``tomllib`` (returns ``None`` on Python < 3.11)."""
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
        return None
    return tomllib.loads(text)


def _codex_profile_user_defined(existing: str) -> bool:
    """True when ``existing`` cannot be safely managed without overriding user config (wp-36c.9).

    Returns ``True`` if content outside the managed block is malformed TOML or
    already defines either managed top-level key (``project_doc_fallback_filenames``
    or ``project_doc_max_bytes``).
    """
    outside = _strip_codex_profile_block(existing)
    try:
        parsed = _parse_toml_or_none(outside)
    except ValueError:  # tomllib.TOMLDecodeError
        return True
    if parsed is not None:
        return any(k in parsed for k in CODEX_PROFILE_MANAGED_KEYS)
    # Fallback when tomllib is unavailable (Python < 3.11): check top-level lines
    # before the first TOML table header.
    top_level = re.split(r"^\s*\[", outside, maxsplit=1, flags=re.MULTILINE)[0]
    key_pat = re.compile(
        r"^\s*(?:" + "|".join(re.escape(k) for k in CODEX_PROFILE_MANAGED_KEYS) + r")\s*=",
        re.MULTILINE,
    )
    return bool(key_pat.search(top_level))


def _sync_codex_profile(dst: Path, *, dry_run: bool, check_only: bool) -> dict[str, Any]:
    """Sync the dedicated Profile V2 file ``~/.codex/wolfeden.config.toml`` (wp-36c.9).

    Preserves user-authored keys outside the managed comment block and never
    modifies ``~/.codex/config.toml``. Validates both the existing file outside
    the block and the merged candidate with ``tomllib.loads`` so a malformed or
    conflicting user file is never corrupted (status ``skipped_user_defined``,
    never drift).
    """
    desired_body = _build_codex_profile_body()
    if dst.is_file():
        try:
            existing = dst.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return {"status": "skipped_user_defined", "path": str(dst)}
        if _codex_profile_user_defined(existing):
            return {"status": "skipped_user_defined", "path": str(dst)}
        candidate = _upsert_managed_block(
            existing,
            _normalize_text(desired_body).rstrip(),
            CODEX_PROFILE_MARKER_START,
            CODEX_PROFILE_MARKER_END,
        )
        try:
            parsed_candidate = _parse_toml_or_none(candidate)
        except ValueError:  # tomllib.TOMLDecodeError
            return {"status": "skipped_user_defined", "path": str(dst)}
        if parsed_candidate is not None and (
            parsed_candidate.get("project_doc_fallback_filenames") != ["CLAUDE.md"]
            or parsed_candidate.get("project_doc_max_bytes") != 131072
        ):
            return {"status": "skipped_user_defined", "path": str(dst)}
    return _sync_managed_block_file(
        desired_body,
        dst,
        start_marker=CODEX_PROFILE_MARKER_START,
        end_marker=CODEX_PROFILE_MARKER_END,
        dry_run=dry_run,
        check_only=check_only,
    )


def resolve_targets(
    explicit_targets: list[str] | None,
    *,
    claude_home: Path,
    gemini_config: Path,
    codex_home: Path,
    all_targets: bool = False,
) -> list[str]:
    if explicit_targets:
        out: list[str] = []
        for raw in explicit_targets:
            for part in raw.split(","):
                t = part.strip().lower()
                if not t:
                    continue
                if t not in VALID_TARGETS:
                    raise ValueError(f"Unknown target '{t}'. Expected one of: {', '.join(VALID_TARGETS)}")
                if t not in out:
                    out.append(t)
        return out

    targets = ["claude", "antigravity"]
    if all_targets or codex_home.is_dir():
        targets.append("codex")
    return targets


def _build_antigravity_plugin_manifest(repo_dir: Path) -> bytes:
    payload = {
        "name": "wolfepack",
        "displayName": "WolfePack",
        "version": _read_version(repo_dir),
        "description": "WolfePack cross-provider skills and workflow rules (synced via scripts/sync-skills.py).",
    }
    return (json.dumps(payload, indent=2) + "\n").encode("utf-8")


def _build_antigravity_rules(repo_dir: Path, *, render_repo_dir: Path | None = None) -> bytes:
    tpl = repo_dir / "templates" / "antigravity-plugin-AGENTS.md"
    target_repo = (
        Path(render_repo_dir).resolve()
        if render_repo_dir is not None
        else resolve_canonical_repo_root(repo_dir)
    )
    if tpl.is_file():
        text = _render_text(tpl.read_text(encoding="utf-8"), target_repo)
        return text.encode("utf-8")
    fallback = _render_text(
        "# WolfePack Global Rules\n\n"
        "- Update your WolfeDen preview via `python <wolfepack-path>/scripts/set-preview.py`.\n"
        "- Sync skills across providers via `python <wolfepack-path>/scripts/sync-skills.py`.\n",
        target_repo,
    )
    return fallback.encode("utf-8")


def _build_standing_rules_text(repo_dir: Path, *, render_repo_dir: Path | None = None) -> str:
    """Return the canonical rendered standing rules as text (shared by all providers)."""
    return _build_antigravity_rules(repo_dir, render_repo_dir=render_repo_dir).decode("utf-8")


def sync_skills(
    *,
    repo_dir: Path = REPO_DIR,
    claude_home: Path | None = None,
    gemini_config: Path | None = None,
    codex_home: Path | None = None,
    targets: list[str] | None = None,
    all_targets: bool = False,
    skill_filter: str | None = None,
    dry_run: bool = False,
    check_only: bool = False,
) -> dict[str, Any]:
    """Validate canonical skills and sync (or check) across all configured provider targets."""
    repo_dir = Path(repo_dir).resolve()
    # Sources (skills, VERSION, templates) are read from ``repo_dir`` itself
    # (honouring an explicit ``--repo``), but rendered paths resolve to the
    # canonical main checkout so a worktree run does not scatter paths across
    # every checkout on the machine.
    canonical_repo_dir = resolve_canonical_repo_root(repo_dir)
    skills_root = repo_dir / "skills"
    if not skills_root.is_dir():
        raise FileNotFoundError(f"Canonical skills directory not found: {skills_root}")

    home = Path.home()
    resolved_claude = Path(claude_home or os.environ.get("CLAUDE_HOME") or (home / ".claude")).expanduser()
    resolved_gemini = Path(gemini_config or os.environ.get("GEMINI_CONFIG_DIR") or (home / ".gemini" / "config")).expanduser()
    resolved_codex = Path(codex_home or os.environ.get("CODEX_HOME") or (home / ".codex")).expanduser()

    active_targets = resolve_targets(
        targets,
        claude_home=resolved_claude,
        gemini_config=resolved_gemini,
        codex_home=resolved_codex,
        all_targets=all_targets,
    )

    skill_dirs = sorted(p for p in skills_root.iterdir() if p.is_dir() and not p.name.startswith("."))
    if skill_filter:
        skill_dirs = [p for p in skill_dirs if p.name == skill_filter]
        if not skill_dirs:
            raise FileNotFoundError(f"Skill '{skill_filter}' not found under {skills_root}")

    validation_errors: list[str] = []
    rendered_by_skill: dict[str, dict[str, bytes]] = {}
    for sdir in skill_dirs:
        errs = validate_skill_dir(sdir)
        validation_errors.extend(errs)
        if not errs:
            rendered_by_skill[sdir.name] = render_skill_files(
                sdir, repo_dir, render_repo_dir=canonical_repo_dir
            )

    # wp-4y0.46: bundle the helper scripts named in ``_BUNDLED_HELPER_SCRIPTS``
    # into their skill's rendered tree (flat inside the skill dir, rendered
    # like every other text file). A missing source helper is a repo error:
    # it fails validation loudly instead of silently shipping a stale copy.
    for sname, helper_rel in _BUNDLED_HELPER_SCRIPTS.items():
        if sname not in rendered_by_skill:
            continue
        helper = repo_dir / helper_rel
        if not helper.is_file():
            validation_errors.append(
                f"{sname}: bundled helper {helper_rel} missing from the repo"
            )
            continue
        helper_bytes = helper.read_bytes()
        if helper.suffix.lower() in TEXT_EXTS:
            try:
                helper_bytes = _render_text(
                    helper_bytes.decode("utf-8"), canonical_repo_dir
                ).encode("utf-8")
            except UnicodeDecodeError:
                pass
        rendered_by_skill[sname][helper.name] = helper_bytes

    if validation_errors:
        return {
            "ok": False,
            "repo_dir": str(repo_dir),
            "canonical_repo_dir": str(canonical_repo_dir),
            "targets": active_targets,
            "skills": [p.name for p in skill_dirs],
            "validation_errors": validation_errors,
            "results": {},
        }

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    results: dict[str, Any] = {}
    has_drift = False

    for target in active_targets:
        target_report: dict[str, Any] = {"skills": {}}
        if target == "claude":
            target_root = resolved_claude / "skills"
            backup_root = resolved_claude
            standing_res = _sync_single_file(
                _build_antigravity_rules(repo_dir, render_repo_dir=canonical_repo_dir),
                resolved_claude / "rules" / "wolfepack-standing-rules.md",
                dry_run=dry_run,
                check_only=check_only,
            )
            target_report["standing_rules"] = standing_res
            if standing_res["status"] in ("missing", "drifted"):
                has_drift = True
        elif target == "antigravity":
            plugin_root = resolved_gemini / "plugins" / "wolfepack"
            target_root = plugin_root / "skills"
            backup_root = plugin_root
            manifest_res = _sync_single_file(
                _build_antigravity_plugin_manifest(repo_dir),
                plugin_root / "plugin.json",
                dry_run=dry_run,
                check_only=check_only,
            )
            rules_res = _sync_single_file(
                _build_antigravity_rules(repo_dir, render_repo_dir=canonical_repo_dir),
                plugin_root / "rules" / "AGENTS.md",
                dry_run=dry_run,
                check_only=check_only,
            )
            target_report["plugin_manifest"] = manifest_res
            target_report["plugin_rules"] = rules_res
            if manifest_res["status"] in ("missing", "drifted") or rules_res["status"] in ("missing", "drifted"):
                has_drift = True
        elif target == "codex":
            target_root = resolved_codex / "skills"
            backup_root = resolved_codex
            codex_rules_res = _sync_managed_block_file(
                _build_standing_rules_text(repo_dir, render_repo_dir=canonical_repo_dir),
                resolved_codex / "AGENTS.md",
                start_marker=STANDING_RULES_MARKER_START,
                end_marker=STANDING_RULES_MARKER_END,
                dry_run=dry_run,
                check_only=check_only,
            )
            target_report["standing_rules"] = codex_rules_res
            if codex_rules_res["status"] in ("missing", "drifted"):
                has_drift = True
            # wp-36c.9: dedicated Profile V2 file for headless launches;
            # never modify config.toml (the user's interactive Codex config).
            codex_profile_res = _sync_codex_profile(
                resolved_codex / CODEX_PROFILE_FILENAME,
                dry_run=dry_run,
                check_only=check_only,
            )
            target_report["codex_profile"] = codex_profile_res
            if codex_profile_res["status"] in ("missing", "drifted"):
                has_drift = True
        else:
            continue

        for sname, file_map in rendered_by_skill.items():
            res = _sync_tree(
                file_map,
                target_root / sname,
                backup_root=backup_root,
                backup_name=sname,
                stamp=stamp,
                dry_run=dry_run,
                check_only=check_only,
            )
            target_report["skills"][sname] = res
            if res["status"] in ("missing", "drifted"):
                has_drift = True

        # Prune retired skills from this provider target. Skipped for --skill runs
        # and when the repo intentionally redefines one of the names.
        if skill_filter is None:
            for rname in RETIRED_SKILLS:
                if rname in rendered_by_skill:
                    continue
                retired_path = target_root / rname
                if not (retired_path.exists() or retired_path.is_symlink()):
                    continue
                target_report.setdefault("retired_skills", {})
                if check_only:
                    target_report["retired_skills"][rname] = {"status": "stale", "path": str(retired_path)}
                    has_drift = True
                elif dry_run:
                    target_report["retired_skills"][rname] = {"status": "would_remove", "path": str(retired_path)}
                else:
                    if retired_path.is_symlink() or retired_path.is_file():
                        retired_path.unlink()
                    else:
                        shutil.rmtree(retired_path)
                    target_report["retired_skills"][rname] = {"status": "removed", "path": str(retired_path)}

        results[target] = target_report

    return {
        "ok": not has_drift,
        "repo_dir": str(repo_dir),
        "canonical_repo_dir": str(canonical_repo_dir),
        "targets": active_targets,
        "skills": sorted(rendered_by_skill.keys()),
        "validation_errors": [],
        "results": results,
    }


def _print_human_report(report: dict[str, Any], *, check_only: bool, dry_run: bool) -> None:
    if report["validation_errors"]:
        print("[sync-skills] Validation failed:", file=sys.stderr)
        for err in report["validation_errors"]:
            print(f"  - {err}", file=sys.stderr)
        return

    mode = "check" if check_only else ("dry-run" if dry_run else "sync")
    print(f"[sync-skills] {mode}: {len(report['skills'])} skill(s) -> {', '.join(report['targets'])}")
    for target, trep in report["results"].items():
        print(f"  [{target}]")
        if "plugin_manifest" in trep:
            print(f"    plugin.json     : {trep['plugin_manifest']['status']} ({trep['plugin_manifest']['path']})")
        if "plugin_rules" in trep:
            print(f"    rules/AGENTS.md : {trep['plugin_rules']['status']} ({trep['plugin_rules']['path']})")
        if "standing_rules" in trep:
            print(f"    standing_rules  : {trep['standing_rules']['status']} ({trep['standing_rules']['path']})")
        if "codex_profile" in trep:
            print(f"    codex_profile   : {trep['codex_profile']['status']} ({trep['codex_profile']['path']})")
        for sname, sres in trep["skills"].items():
            extra = f" (backup: {sres['backup']})" if sres.get("backup") else ""
            print(f"    {sname:<18}: {sres['status']}{extra}")
        if trep.get("retired_skills"):
            for rname, rres in trep["retired_skills"].items():
                print(f"    {rname:<18}: {rres['status']} (retired)")
    if check_only:
        if report["ok"]:
            print("[sync-skills] OK: all providers are in sync.")
        else:
            print("[sync-skills] DRIFT DETECTED: run `python scripts/sync-skills.py` to fix.", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate and sync WolfePack skills across Claude Code, Antigravity, and Codex."
    )
    parser.add_argument("--repo", default=str(REPO_DIR), help="Path to wolfepack checkout")
    parser.add_argument("--claude-home", default="", help="Override ~/.claude directory")
    parser.add_argument("--gemini-config", default="", help="Override ~/.gemini/config directory")
    parser.add_argument("--codex-home", default="", help="Override ~/.codex directory")
    parser.add_argument(
        "--targets",
        action="append",
        help="Comma-separated target list (claude,antigravity,codex). Defaults to claude,antigravity (+ codex if ~/.codex exists).",
    )
    parser.add_argument("--all-targets", action="store_true", help="Include codex even if ~/.codex does not exist yet")
    parser.add_argument("--skill", default="", help="Sync or check a single skill by folder name")
    parser.add_argument("--dry-run", action="store_true", help="Show planned changes without writing files")
    parser.add_argument("--check", action="store_true", help="Validate and exit non-zero if any provider has drifted")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = sync_skills(
            repo_dir=Path(args.repo),
            claude_home=Path(args.claude_home) if args.claude_home else None,
            gemini_config=Path(args.gemini_config) if args.gemini_config else None,
            codex_home=Path(args.codex_home) if args.codex_home else None,
            targets=args.targets,
            all_targets=args.all_targets,
            skill_filter=args.skill.strip() or None,
            dry_run=args.dry_run,
            check_only=args.check,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[sync-skills] Error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_human_report(report, check_only=args.check, dry_run=args.dry_run)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
