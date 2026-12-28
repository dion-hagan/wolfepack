"""Lean headless Codex plugin profile for WolfeDen runs (wp-36c.10).

Headless WolfeDen Codex runs inherit the operator's interactive ``~/.codex``
home (wp-4y0.32 points ``CODEX_HOME`` at the real host dir so a codex Pup can
authenticate), so every desktop-only plugin/MCP entry enabled in the
interactive config -- computer-use (CUA), Office automation, ``node_repl``,
browser / desktop automation bloat -- loads into every headless turn. That is
noise at best and desktop control at worst on a machine with no display.

This module is the wp-36c.10 mechanism. It follows the wp-36c.9 pattern
exactly: a dedicated ``[profiles.wolfeden]`` surface, a user-defined table is
an explicit override (skip the file), never drift, never duplicate.

Surfaces (all pure text-in/text-out except the writer, which takes an
explicit caller-supplied path and NEVER defaults to the live home):

* :func:`detect_desktop_bloat` parses a config.toml text and returns the
  plugin entries whose *name* matches :data:`DESKTOP_BLOAT_PATTERNS` and that
  are not already disabled. Detection is name-driven: a config key is only
  ever emitted for an entry that actually exists in the parsed config, so a
  fabricated plugin name can never reach ``codex exec``.
* :func:`codex_lean_profile_args` renders per-invocation ``-c
  mcp_servers.<name>.enabled=false`` argv fragments -- the same proven
  ``-c key=value`` override mechanism wp-4y0.28 uses for
  ``model_reasoning_effort``. Leaf-set semantics: the interactive config file
  is never mutated and sibling entries are untouched. This is the surface
  the launch wiring appends next to the existing ``model_args``.
* :func:`render_lean_profile_block`, :func:`lean_profile_merge_plan` and
  :func:`write_lean_headless_profile` provide the file-managed surface for
  the sync-skills.py-style owner: an idempotent, marker-delimited
  ``[profiles.wolfeden]`` block. Caveat: if codex profile activation replaces
  nested tables wholesale instead of leaf-merging, this block would drop the
  operator's sibling MCP servers from headless runs -- the argv surface above
  is leaf-set and always safe, so verify the profile merge semantics (and the
  ``enabled`` leaf) against the installed CLI before enabling the file
  surface.

Key provenance (read before extending):

* The only config key shape emitted is ``<table>.<name>.enabled = false``.
  ``mcp_servers`` is the plugin-shaped table proven by this repo's codex
  wiring (server.py translates ``mcp_tool_call`` events out of the
  ``codex exec --json`` stream). :data:`PLUGIN_TABLES` grows only after a
  human verifies the table shape in the installed codex CLI.
* Gate0 Standing Rule #8 Tier-3 blocks Pup execution of the codex CLI, so
  the installed codex-cli 0.179.0 schema could not be verified from this
  session (the same blocker wp-36c.9 recorded). Until a human confirms the
  ``enabled`` leaf against ``codex --help`` / the CLI schema,
  :data:`EXPLICIT_HEADLESS_DISABLES` stays empty: built-in plugins that are
  NOT present in config.toml are never emitted as guessed keys.
* Nothing here touches interactive settings: the merge preserves every byte
  outside the managed block (comments, formatting, line endings), and an
  unparseable config fails safe to "emit nothing".

Wiring handoff (owned by the parent, not by this bead): the spawn owners
(wp-36c.9 profile plumbing / wp-36c.12 launch args) append
``codex_lean_profile_args(config_text)`` next to ``-m`` /
``-c model_reasoning_effort=`` in the codex argv -- ``model_args`` position
rules (fresh vs ``resume``) are theirs, not re-derived here. This module
deliberately imports nothing from ``server``/``providers`` so it cannot
perturb the frozen monolith (Monolith Freeze, CLAUDE.md section 22).
"""
from __future__ import annotations

import dataclasses
import os
import pathlib
import re
import tempfile
import tomllib

__all__ = [
    "HEADLESS_PROFILE_NAME",
    "LEAN_DISABLE_FLAG",
    "LEAN_DISABLE_VALUE",
    "PLUGIN_TABLES",
    "EXPLICIT_HEADLESS_DISABLES",
    "DESKTOP_BLOAT_PATTERNS",
    "MARKER_START",
    "MARKER_END",
    "BloatEntry",
    "detect_desktop_bloat",
    "codex_lean_profile_args",
    "render_lean_profile_entries",
    "render_lean_profile_block",
    "lean_profile_merge_plan",
    "merge_lean_profile_block",
    "write_lean_headless_profile",
]

#: Profile table name, matching the wp-36c.9 ``[profiles.wolfeden]`` pattern.
HEADLESS_PROFILE_NAME = "wolfeden"

#: The single disable flag this module emits. Provenance: ``mcp_servers``
#: entries carry an ``enabled`` leaf in the codex config family; the exact
#: leaf still needs human confirmation against the installed codex CLI
#: (Gate0 Tier-3 blocks Pup CLI verification -- wp-36c.9's recorded blocker).
LEAN_DISABLE_FLAG = "enabled"

#: TOML literal for the disable value (bare ``false`` parses as a TOML bool
#: in both the profile table and a ``-c key=value`` override).
LEAN_DISABLE_VALUE = "false"

#: Plugin-shaped tables scanned for desktop-bloat entries. ``mcp_servers`` is
#: the only table shape proven by this repo's codex wiring (the ``--json``
#: stream carries ``mcp_tool_call`` events, server.py's codex event
#: translation). Extend only after a human verifies the table in the
#: installed codex CLI schema.
PLUGIN_TABLES: tuple[str, ...] = ("mcp_servers",)

#: Built-in (not config-declared) disables as ``(table, name)`` pairs. EMPTY
#: until a human verifies the key shape against the installed codex CLI:
#: emitting a guessed key for a plugin that is not in config.toml is exactly
#: the "fabricated key makes ``codex exec`` reject the profile" failure the
#: wp-36c.10 bead forbids.
EXPLICIT_HEADLESS_DISABLES: tuple[tuple[str, str], ...] = ()

#: Managed-block marker comments (TOML ``#`` comments, the config.toml
#: analogue of sync-skills.py's ``<!-- WOLFE_STANDING_RULES_* -->`` markers).
MARKER_START = "# <WOLFE_CODEX_LEAN_PROFILE_START wp-36c.10>"
MARKER_END = "# <WOLFE_CODEX_LEAN_PROFILE_END wp-36c.10>"

#: Name patterns for desktop-only / noisy interactive bloat (wp-36c.10):
#: CUA / computer-use, Office, node_repl and browser/desktop automation.
#: Matched case-insensitively against the entry NAME only -- never against
#: config content. The list biases toward detection (a false positive only
#: costs a headless run a tool it did not need); tune here after the human
#: CLI verification, not at the call sites.
DESKTOP_BLOAT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\bcua\b"),
    re.compile(r"(?i)computer[-_ ]?use"),
    re.compile(r"(?i)\boffice"),          # office, office365, ms-office, ...
    re.compile(r"(?i)node[-_ ]?repl"),
    re.compile(r"(?i)\bdesktop"),
    re.compile(r"(?i)\bbrowser"),
    re.compile(r"(?i)playwright"),
    re.compile(r"(?i)puppeteer"),
    re.compile(r"(?i)chrome[-_ ]?devtools"),
    re.compile(r"(?i)screen[-_ ]?(control|capture)"),
    re.compile(r"(?i)ui[-_ ]?automation"),
    re.compile(r"(?i)\bscreenshot"),
)

#: TOML bare-key charset (A-Za-z0-9_-); names outside it are quoted.
_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")


@dataclasses.dataclass(frozen=True)
class BloatEntry:
    """One detected desktop-bloat plugin entry.

    ``dotted_key`` is the TOML dotted path to the entry (``mcp_servers.office``
    or ``mcp_servers."my.office tools"`` when the name needs quoting); the
    emitted disable key appends ``.enabled``.
    """

    table: str
    name: str
    dotted_key: str
    matched: str


def _key_token(name: str) -> str:
    """Render one TOML key segment: bare when safe, quoted otherwise."""
    if _BARE_KEY_RE.fullmatch(name):
        return name
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    return '"%s"' % escaped


def _matches_bloat(name: str) -> str | None:
    for pattern in DESKTOP_BLOAT_PATTERNS:
        if pattern.search(name):
            return pattern.pattern
    return None


def _entry_is_enabled(value: object) -> bool:
    """True unless the entry explicitly carries ``enabled = false``.

    Absent or non-``False`` values (including ``true``) count as enabled: the
    headless surface overrides an interactive ``true`` while preserving the
    operator's file untouched.
    """
    if isinstance(value, dict):
        return value.get(LEAN_DISABLE_FLAG) is not False
    return True


def detect_desktop_bloat(config_text: str) -> list[BloatEntry]:
    """Return the enabled desktop-bloat plugin entries in a config.toml text.

    Fail-safe contract: an unparseable config yields ``[]`` (never emit
    against a config codex itself would reject); an empty/missing config
    yields only :data:`EXPLICIT_HEADLESS_DISABLES` entries (empty today).
    """
    text = str(config_text or "")
    try:
        parsed = tomllib.loads(text) if text.strip() else {}
    except (tomllib.TOMLDecodeError, ValueError):
        return []
    entries: list[BloatEntry] = []
    for table in PLUGIN_TABLES:
        section = parsed.get(table)
        if not isinstance(section, dict):
            continue
        for name, value in section.items():
            name_str = str(name)
            if not _entry_is_enabled(value):
                continue
            hit = _matches_bloat(name_str)
            if hit:
                entries.append(BloatEntry(
                    table=table,
                    name=name_str,
                    dotted_key="%s.%s" % (table, _key_token(name_str)),
                    matched=hit,
                ))
    for table, name in EXPLICIT_HEADLESS_DISABLES:
        entries.append(BloatEntry(
            table=table,
            name=name,
            dotted_key="%s.%s" % (table, _key_token(name)),
            matched="explicit",
        ))
    return entries


def codex_lean_profile_args(config_text: str) -> list[str]:
    """Per-invocation argv fragments disabling desktop bloat for headless runs.

    Returns ``["-c", "<table>.<name>.enabled=false", ...]`` pairs (stable,
    config order), or ``[]`` when nothing is detected. The launch wiring
    appends these next to the existing ``-m`` / ``-c model_reasoning_effort=``
    ``model_args``; the fragments carry no exec-level or positional flags, so
    the fresh-vs-``resume`` argument-order rules stay with the spawn owner.
    """
    args: list[str] = []
    for entry in detect_desktop_bloat(config_text):
        args.extend(["-c", "%s.%s=%s" % (entry.dotted_key, LEAN_DISABLE_FLAG, LEAN_DISABLE_VALUE)])
    return args


def render_lean_profile_entries(config_text: str) -> list[str]:
    """TOML dotted-key lines for the managed ``[profiles.wolfeden]`` table."""
    return [
        "%s.%s = %s" % (entry.dotted_key, LEAN_DISABLE_FLAG, LEAN_DISABLE_VALUE)
        for entry in detect_desktop_bloat(config_text)
    ]


def render_lean_profile_block(
    config_text: str,
    *,
    profile_name: str = HEADLESS_PROFILE_NAME,
) -> str:
    """Render the marker-delimited managed profile block, or "" when lean.

    The block is standalone-valid TOML (a ``[profiles.<name>]`` table of
    dotted disable keys). When the config carries no desktop bloat there is
    nothing to manage and the block is empty, so callers never write a
    hollow profile.
    """
    entries = detect_desktop_bloat(config_text)
    if not entries:
        return ""
    lines = [
        MARKER_START,
        "# Managed by wolfepack (wp-36c.10): lean headless Codex plugin profile.",
        "# Disables desktop-only bloat (CUA / Office / node_repl / browser and",
        "# desktop automation) for headless WolfeDen runs. Every byte outside",
        "# this block -- including the interactive top-level config -- is",
        "# preserved. Define your own [profiles.%s] table to take over." % profile_name,
        "[profiles.%s]" % profile_name,
    ]
    for entry in entries:
        lines.append("%s.%s = %s" % (entry.dotted_key, LEAN_DISABLE_FLAG, LEAN_DISABLE_VALUE))
    lines.append(MARKER_END)
    return "\n".join(lines) + "\n"


def _owns_wolfeden_profile_header(line: str, profile_name: str) -> bool:
    """True when ``line`` opens a ``profiles.<profile_name>`` (or sub-)table.

    Handles bare and quoted key segments and the ``[[...]]`` array form; any
    hit marks the file user-owned (wp-36c.9 explicit-override semantics).
    Conservative direction: a mis-hit skips the file rather than mutating it.
    """
    stripped = line.strip()
    if not stripped.startswith("["):
        return False
    body = stripped.lstrip("[").rstrip("]")
    segments = [seg.strip().strip('"').strip("'") for seg in body.split(".")]
    if len(segments) < 2:
        return False
    return segments[0] == "profiles" and segments[1] == str(profile_name)


def _dominant_newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _find_marker_region(lines: list[str]) -> tuple[int, int]:
    """Indexes of the first MARKER_START .. MARKER_END pair, (-1, -1) if none.

    A start marker without a following end marker also yields (-1, -1): the
    caller treats an unpaired marker as corrupt managed state and hands off.
    """
    start_idx = -1
    for idx, line in enumerate(lines):
        if line.strip() == MARKER_START:
            start_idx = idx
            break
    if start_idx < 0:
        return -1, -1
    for idx in range(start_idx + 1, len(lines)):
        if lines[idx].strip() == MARKER_END:
            return start_idx, idx
    return -1, -1


def lean_profile_merge_plan(config_text: str, block: str) -> tuple[str, str]:
    """Idempotent merge of the managed block into a config.toml text.

    Returns ``(new_text, reason)`` with reason one of:

    * ``empty_block``    -- nothing to manage and no stale managed region;
      text returned untouched;
    * ``removed``        -- the config no longer carries desktop bloat and a
      stale managed region existed: the region is dropped (never drift, the
      wp-36c.9 pattern). An unparseable config is never touched: detection
      fails closed, so removal would risk deleting a healthy block;
    * ``user_override``  -- a user/other-owned ``profiles.wolfeden`` table
      exists outside the managed markers: the file is an explicit override
      (wp-36c.9 semantics) and is returned untouched;
    * ``corrupt_block``  -- a start marker exists without its end marker:
      the file is returned untouched rather than guessed at;
    * ``replaced`` / ``unchanged`` -- the managed region was (re)written;
    * ``appended``       -- no markers and no user table: the block is
      appended, preserving the original bytes and newline style.
    """
    text = str(config_text or "")
    block = str(block or "")
    lines = text.splitlines(keepends=True)
    start_idx, end_idx = _find_marker_region(lines)
    dominant = _dominant_newline(text)

    if not block.strip():
        if start_idx < 0:
            return text, "empty_block"
        try:
            tomllib.loads(text)
        except (tomllib.TOMLDecodeError, ValueError):
            return text, "empty_block"
        new_text = "".join(lines[:start_idx] + lines[end_idx + 1:])
        return (text, "unchanged") if new_text == text else (new_text, "removed")

    if start_idx >= 0:
        # Markers present: the region is managed by us. A user-owned table
        # anywhere outside it still wins (explicit override, skip the file).
        for line in lines[:start_idx] + lines[end_idx + 1:]:
            if _owns_wolfeden_profile_header(line, HEADLESS_PROFILE_NAME):
                return text, "user_override"
        block_lines = [ln + dominant for ln in block.splitlines()]
        new_lines = lines[:start_idx] + block_lines + lines[end_idx + 1:]
        new_text = "".join(new_lines)
        return (text, "unchanged") if new_text == text else (new_text, "replaced")

    # No markers: an unpaired start marker was already folded into (-1, -1)
    # by _find_marker_region only when no end follows it -- detect that here
    # so a corrupt region is never appended past.
    if any(line.strip() == MARKER_START for line in lines):
        return text, "corrupt_block"
    for line in lines:
        if _owns_wolfeden_profile_header(line, HEADLESS_PROFILE_NAME):
            return text, "user_override"
    new_lines = list(lines)
    if new_lines and not new_lines[-1].endswith(("\n", "\r")):
        new_lines[-1] = new_lines[-1].rstrip("\r\n") + dominant
    new_lines.extend(ln + dominant for ln in block.splitlines())
    new_text = "".join(new_lines)
    return (text, "unchanged") if new_text == text else (new_text, "appended")


def merge_lean_profile_block(config_text: str, block: str) -> str:
    """Text-only merge wrapper around :func:`lean_profile_merge_plan`."""
    new_text, _reason = lean_profile_merge_plan(config_text, block)
    return new_text


def _atomic_write_text(path: pathlib.Path, text: str) -> None:
    """Write ``text`` to ``path`` via a same-directory temp file + replace.

    ``newline=""`` keeps the text's own line endings byte-exact (the merge
    preserves the file's dominant style); utf-8 without a BOM.
    """
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=path.name + ".", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_lean_headless_profile(
    config_path: str | os.PathLike[str],
    *,
    dry_run: bool = False,
) -> dict:
    """Ensure the managed lean profile in an explicit config.toml path.

    The ONLY I/O surface in this module, and it never resolves the live
    ``~/.codex`` home on its own: the caller passes the path (tests pass a
    tempdir; a future sync-skills.py owner passes ``$CODEX_HOME/config.toml``
    or ``--codex-home``). A missing file is never created (``missing_file``:
    codex writes its own config.toml on first run, and an empty config has no
    bloat to disable anyway). An unparseable config fails safe to an empty
    block, so the file is left byte-identical.

    Report dict: ``ok``, ``path``, ``changed``, ``wrote``, ``reason``
    (``appended`` / ``replaced`` / ``unchanged`` / ``removed`` /
    ``user_override`` / ``corrupt_block`` / ``empty_block`` / ``missing_file`` /
    ``read_error`` / ``write_error``) and ``error`` when an OSError was caught.
    """
    path = pathlib.Path(config_path)
    report: dict = {"ok": True, "path": str(path), "changed": False,
                    "wrote": False, "reason": ""}
    try:
        if path.exists():
            with path.open("r", encoding="utf-8", newline="") as handle:
                original = handle.read()
        else:
            report["reason"] = "missing_file"
            return report
    except OSError as exc:
        report["ok"] = False
        report["reason"] = "read_error"
        report["error"] = str(exc)
        return report

    block = render_lean_profile_block(original)
    new_text, reason = lean_profile_merge_plan(original, block)
    report["reason"] = reason
    if new_text == original:
        return report
    report["changed"] = True
    if dry_run:
        return report
    try:
        _atomic_write_text(path, new_text)
    except OSError as exc:
        report["ok"] = False
        report["reason"] = "write_error"
        report["error"] = str(exc)
        return report
    report["wrote"] = True
    return report