#!/usr/bin/env python3
"""Gate 0 Zone C/D + plugin RPC pipe fence for Pup roles (wp-3qi.5, spec §6).

The wolfeden-plugin-system spec (§6 "Gate 0 Security & Trust Tier Matrix") gives
Migration Pups / reviewers / workers a HARD DENY on Zone C (host-local plugin
state) and Zone D (OS secret vault), including the plugin RPC named pipes and
unix sockets. This module is the single stdlib-only detector shared by:

* ``hooks/pretooluse-gate0.py``   (JSON PreToolUse decision, before policy load)
* ``hooks/project-fence-hook.py`` (exit-2 fence, independent of project policy)
* ``packages/wolfeden/permissions.py`` (Tier-3 verdict for direct callers)
* ``packages/wolfeden/plugin_export.py`` (Zone B/C/D root resolution)

Zones (``home_root`` = ``WOLFEPACK_HOME`` env override, else ``~/.wolfepack``):

* Zone B (portable plugin packages): ``<home_root>/plugins/<id>/`` — NOT fenced
  for Pups (read/patch is the Migration Pup's job).
* Zone C (host-local state):         ``<home_root>/local/**`` (includes
  ``local/plugins/**``) — HARD DENY for Pup roles.
* Zone D (secret stores):            ``<home_root>/vault/**`` plus any
  ``plugin-vault*`` / ``plugin-secrets*`` path component — HARD DENY.
* Plugin RPC pipes/sockets:          ``\\\\.\\pipe\\wolfepack-plugin-*``,
  ``//./pipe/wolfepack-plugin-*``, ``/tmp/wolfepack-plugin-*.sock`` and any
  ``wolfepack-plugin-*.sock`` — HARD DENY.

Detection is deliberately fail-closed against obfuscation:

* percent-encoded traversal (``%2e`` ``%2f`` ``%5c`` ``%00``, any hex case,
  decoded repeatedly up to 3 rounds so double encoding cannot slip through);
* lexical ``..`` traversal (collapsed WITHOUT filesystem access);
* symlink / junction escapes (``os.path.realpath`` containment — a link inside
  the project fence that resolves into Zone C/D still denies).

Trade-off (documented for reviewers): shell commands are scanned in TWO
layers. (a) TEXT — a command that merely mentions a Zone C/D marker (e.g.
``grep '.wolfepack/local' package.py``) also denies, in the raw command and in
quote-stripped / concat-collapsed forms, so ``"local"`` / ``'local'`` /
``a + b`` obfuscation cannot dodge the scan. That is intentional:
distinguishing "access" from "mention" in shell text is unreliable
(substitutions, quoting, encoding), and Gate 0 fails closed. (b) TOKENS —
WOLFEPACK_HOME variable spellings are expanded and every whitespace / ``=``
-split token runs the same lexical + realpath zone containment as file-tool
paths, so a custom WOLFEPACK_HOME root (text without a ``.wolfepack`` marker)
is fenced too. The pipe regex is narrower (``pipe/wolfepack-plugin-*`` or
``wolfepack-plugin-*.sock``) so bare prose about the prefix is not fenced.

Never raises; every function returns a value.
"""

from __future__ import annotations

import os
import pathlib
import re
import urllib.parse
from typing import Any

#: Roles that get the HARD DENY (mirrors hooks/pretooluse-gate0.py ``_PUP_ROLES``).
PUP_ROLES = frozenset({"pup", "reviewer", "worker"})

#: Audit slug the Gate 0 hooks report for a zone-fence denial.
ZONE_FENCE_RULE_ID = "tier3:zone_fence_violation"

_SHELL_TOOL_NAMES = frozenset({"bash", "powershell", "run_command"})
_READ_FILE_TOOLS = frozenset(
    {"read", "glob", "grep", "read_file", "list_dir", "find_by_name", "grep_search"}
)
_WRITE_FILE_TOOLS = frozenset(
    {"edit", "write", "multiedit", "notebookedit", "write_file", "edit_file"}
)

_SHELL_COMMAND_KEYS = ("command", "CommandLine", "cmd")
# MF-3 (review Topaz): MUST stay a STRICT SUPERSET of hooks/pretooluse-gate0.py's
# ``_PATH_KEYS`` (unit-tested in tests/test_plugin_zone_fence_and_export.py).
# Gate 0's keys are the core contract; zone_fence adds the extra tool_input
# surfaces other packs emit, so the fence never scans a narrower surface.
_PATH_KEYS = (
    "file_path",
    "path",
    "notebook_path",
    "directory",
    "TargetFile",
    "Path",
    "SearchPath",
    "AbsolutePath",
    # zone_fence extras (additive beyond the Gate 0 core list — MF-3):
    "cwd",
    "filename",
    "file_name",
    "target_file",
)
_NESTED_PATH_LIST_KEYS = ("edits", "paths", "files", "targets")

# Zone markers. The lookahead keeps ``.wolfepack/local-backup`` / ``locality``
# from matching while still catching every real path reference and end-of-string.
_ZONE_C_MARKER_RE = re.compile(r"\.wolfepack[/\\]local(?=[/\\\s\"')\]},;]|$)", re.IGNORECASE)
_ZONE_D_MARKER_RE = re.compile(r"\.wolfepack[/\\]vault(?=[/\\\s\"')\]},;]|$)", re.IGNORECASE)
_VAULT_BASENAME_RE = re.compile(r"\bplugin-(?:vault|secrets)[A-Za-z0-9._-]*", re.IGNORECASE)
_RPC_PIPE_RE = re.compile(
    r"pipe[/\\]+wolfepack-plugin-[A-Za-z0-9._-]*"
    r"|wolfepack-plugin-[A-Za-z0-9._-]*\.sock\b",
    re.IGNORECASE,
)

# MF-1 (review Topaz): WOLFEPACK_HOME variable spellings expanded before shell
# path checks — ``$WOLFEPACK_HOME``, ``${WOLFEPACK_HOME}``, ``%WOLFEPACK_HOME%``
# (cmd.exe) and ``$env:WOLFEPACK_HOME`` (PowerShell).
_HOME_VAR_RE = re.compile(
    r"\$\{WOLFEPACK_HOME\}|\$env:WOLFEPACK_HOME\b|\$WOLFEPACK_HOME\b|%WOLFEPACK_HOME%"
)

# MF-2 (review Topaz): whitespace-flanked ``+`` collapsed when re-scanning
# string concatenation — after quote-stripping, PowerShell/bash ``a + b``
# concatenation (``'/x/' + 'y'``) becomes one path token.
_CONCAT_RE = re.compile(r"\s*\+\s*")

_ZONE_LABELS = {
    "zone_c": "Zone C host-local state (~/.wolfepack/local)",
    "zone_d": "Zone D secret store (~/.wolfepack/vault / plugin-vault* / plugin-secrets*)",
    "rpc_pipe": "plugin RPC pipe/socket (wolfepack-plugin-* pipe or .sock)",
    "traversal": "an encoded or traversal-obfuscated protected path",
}

_MAX_DECODE_ROUNDS = 3


# --------------------------------------------------------------------------
# Zone roots
# --------------------------------------------------------------------------
def home_root(env: dict[str, str] | None = None) -> pathlib.Path:
    """The ``.wolfepack`` state root: ``WOLFEPACK_HOME`` override, else ``~/.wolfepack``."""
    e = os.environ if env is None else env
    override = str(e.get("WOLFEPACK_HOME") or "").strip()
    if override:
        try:
            return pathlib.Path(override).expanduser().resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            pass
    try:
        return (pathlib.Path.home() / ".wolfepack").resolve(strict=False)
    except (OSError, RuntimeError, ValueError):
        return pathlib.Path.home() / ".wolfepack"


def zone_b_root(env: dict[str, str] | None = None) -> pathlib.Path:
    """Zone B: portable plugin packages (``<home_root>/plugins``)."""
    return home_root(env) / "plugins"


def zone_c_root(env: dict[str, str] | None = None) -> pathlib.Path:
    """Zone C: host-local state (``<home_root>/local``)."""
    return home_root(env) / "local"


def zone_d_root(env: dict[str, str] | None = None) -> pathlib.Path:
    """Zone D: secret store root (``<home_root>/vault``)."""
    return home_root(env) / "vault"


def _norm_path(text: Any) -> str:
    """Forward-slash, case-folded (Windows) path string for containment checks."""
    t = str(text or "").replace("\\", "/")
    if os.name == "nt":
        t = t.lower()
    return t


def _contains(child_norm: str, root_norm: str) -> bool:
    """Prefix-safe, case-insensitive containment: ``child`` equals or sits under ``root``.

    Always folds case (not only on Windows) so uppercase percent-encoding and
    case-insensitive filesystems (macOS APFS, Samba, casefold ext4) cannot
    bypass Zone C/D containment on POSIX.
    """
    if not root_norm or not child_norm:
        return False
    root = root_norm.rstrip("/").lower()
    if not root or root == "/":
        return False
    child_low = child_norm.lower()
    return child_low == root or child_low.startswith(root + "/")


def _lexical_abs(text: Any, base: str | None = None) -> str:
    """Lexical normalization (separators, ``~``, ``.``/``..``) — NO filesystem access.

    ``..`` segments are collapsed without resolving symlinks; a pop that would
    cross a drive/root anchor stops the collapse (the raw marker scan and the
    realpath check below are the backstops for such exotic inputs).
    """
    raw = str(text or "").strip()
    if not raw:
        return ""
    try:
        p = pathlib.Path(raw).expanduser()
    except (OSError, RuntimeError, ValueError):
        return _norm_path(raw)
    if not p.is_absolute() and base:
        try:
            p = pathlib.Path(str(base)).expanduser() / p
        except (OSError, RuntimeError, ValueError):
            return _norm_path(raw)
    if not p.is_absolute():
        return _norm_path(str(p))
    parts: list[str] = []
    for seg in str(p).replace("\\", "/").split("/"):
        if not seg or seg == ".":
            continue
        if seg == "..":
            if parts and parts[-1] not in ("", "/") and not re.match(r"^[A-Za-z]:$", parts[-1]):
                parts.pop()
                continue
            # Would cross the root/drive anchor: keep the raw form instead.
            return _norm_path(str(p))
        parts.append(seg)
    joined = "/".join(parts)
    if str(p).startswith(("/", "\\")) and not joined.startswith("/"):
        joined = "/" + joined
    return _norm_path(joined)


def _decoded_variants(text: Any) -> list[str]:
    """``[raw, decoded x1..x3]`` until stable — defeats single/double percent encoding."""
    variants: list[str] = []
    current = str(text or "")
    for _ in range(_MAX_DECODE_ROUNDS + 1):
        variants.append(current)
        try:
            decoded = urllib.parse.unquote(current)
        except (ValueError, UnicodeError):
            break
        if decoded == current:
            break
        current = decoded
    return variants


def _zone_hit_for_abs_path(path_norm: str, env: dict[str, str] | None) -> str | None:
    """Zone C/D containment + vault-basename hit for a normalized ABSOLUTE path."""
    if not path_norm:
        return None
    hr = home_root(env)
    # Covers the default ~/.wolfepack root AND a custom WOLFEPACK_HOME (the
    # containment is computed from the resolved root, so the root's own name
    # never matters).
    zone_c = _norm_path(str(hr / "local"))
    zone_d = _norm_path(str(hr / "vault"))
    if _contains(path_norm, zone_c):
        return "zone_c"
    if _contains(path_norm, zone_d):
        return "zone_d"
    for seg in path_norm.split("/"):
        if seg and _VAULT_BASENAME_RE.search(seg):
            return "zone_d"
    return None


def _marker_hit(text: Any) -> str | None:
    """Marker-text scan across raw + decoded + separator-normalized variants."""
    for variant in _decoded_variants(text):
        if "\x00" in variant:
            return "traversal"
        nv = variant.replace("\\", "/")
        if _ZONE_C_MARKER_RE.search(nv):
            return "zone_c"
        if _ZONE_D_MARKER_RE.search(nv):
            return "zone_d"
        if _RPC_PIPE_RE.search(nv):
            return "rpc_pipe"
        if _VAULT_BASENAME_RE.search(nv):
            return "zone_d"
    return None


def _extract_paths(tool_input: dict[str, Any]) -> list[str]:
    """Collect unique path strings from a file-tool input dict (same keys as Gate 0)."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        if isinstance(val, str):
            cleaned = val.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                found.append(cleaned)

    def _walk(obj: Any) -> None:
        if isinstance(obj, str):
            _add(obj)
            return
        if isinstance(obj, list):
            for item in obj:
                _walk(item)
            return
        if isinstance(obj, dict):
            for key in _PATH_KEYS:
                if key in obj:
                    _add(obj.get(key))
            for key in _NESTED_PATH_LIST_KEYS:
                nested = obj.get(key)
                if isinstance(nested, (list, dict, str)):
                    _walk(nested)

    if isinstance(tool_input, dict):
        _walk(tool_input)
    return found


def _path_hit(raw: Any, *, cwd: str | None = None, env: dict[str, str] | None = None) -> str | None:
    """Zone hit for one file-tool target path (marker, lexical, and realpath checks)."""
    text = str(raw or "").strip()
    if not text:
        return None
    hit = _marker_hit(text)
    if hit:
        return hit
    candidates = [text] + [v for v in _decoded_variants(text) if v != text]
    for cand in candidates:
        cand = cand.strip()
        if not cand:
            continue
        lex = _lexical_abs(cand, base=cwd)
        zone_hit = _zone_hit_for_abs_path(lex, env)
        if zone_hit:
            return zone_hit
        # Symlink / junction escape: resolve against the real filesystem.
        try:
            p = pathlib.Path(cand).expanduser()
            if not p.is_absolute() and cwd:
                p = pathlib.Path(str(cwd)).expanduser() / p
            if p.is_absolute():
                real = _norm_path(os.path.realpath(str(p)))
                zone_hit = _zone_hit_for_abs_path(real, env)
                if zone_hit:
                    return zone_hit
                lex2 = _lexical_abs(real)
                zone_hit = _zone_hit_for_abs_path(lex2, env)
                if zone_hit:
                    return zone_hit
        except (OSError, RuntimeError, ValueError):
            pass
    return None


def _expand_home_vars(text: str, env: dict[str, str] | None) -> str:
    """Replace WOLFEPACK_HOME variable spellings with the resolved home root.

    When the variable is not set in ``env`` the default ``~/.wolfepack`` root is
    substituted instead — fail-closed: the shell this command would really run
    in may have the variable set even though this payload does not carry it.
    """
    root = str(home_root(env))
    # Lambda replacement: a Windows root (C:\Users\...) must never be treated
    # as re-pattern escapes by re.sub.
    return _HOME_VAR_RE.sub(lambda _m: root, text)


def _shell_command_forms(command: str) -> list[str]:
    """Raw + quote-stripped + concat-collapsed command forms (MF-2).

    Quote-split (``~/.wolfepack/"local"/x``) and string concatenation
    (``($env:USERPROFILE + '/.wolfepack/' + 'local/x')``) obfuscation is
    re-scanned in both derived forms; the raw form keeps the fail-closed
    mention behaviour of the original text scan.
    """
    forms = [command]
    stripped = command.replace('"', "").replace("'", "")
    forms.append(stripped)
    collapsed = _CONCAT_RE.sub("", stripped)
    if collapsed != stripped:
        forms.append(collapsed)
    return forms


def _shell_tokens(form: str) -> list[str]:
    """Whitespace tokens plus every ``=``-split value segment (MF-1).

    ``--file=/custom/wp/local/x`` yields both the token and ``/custom/wp/local/x``;
    ``~`` expansion is left to :func:`_path_hit` (expanduser).
    """
    tokens: list[str] = []
    for tok in form.split():
        tokens.append(tok)
        if "=" in tok:
            tokens.extend(part for part in tok.split("=")[1:] if part)
    return tokens


def _shell_hit(command: Any, env: dict[str, str] | None = None, *,
               cwd: str | None = None) -> str | None:
    """Zone hit for a raw shell command string (MF-1 + MF-2).

    Two layers, both fail-closed (see the module trade-off note):

    1. Text marker scan of the raw command, of the quote-stripped /
       concat-collapsed forms, and of the home-variable-expanded forms — a
       Zone C/D marker or RPC pipe mention denies.
    2. Token-level containment: WOLFEPACK_HOME variables expanded, tokens
       ``=``-split, then the same lexical + ``os.path.realpath`` zone checks as
       file-tool paths (with ``env`` and ``cwd``) — catches custom
       WOLFEPACK_HOME roots whose text carries no ``.wolfepack`` marker.
    """
    if not isinstance(command, str) or not command.strip():
        return None
    for form in _shell_command_forms(command):
        hit = _marker_hit(form)
        if hit:
            return hit
        expanded = _expand_home_vars(form, env)
        if expanded != form:
            hit = _marker_hit(expanded)
            if hit:
                return hit
        for tok in _shell_tokens(expanded):
            hit = _path_hit(tok, cwd=cwd, env=env)
            if hit:
                return hit
    return None


def pup_zone_denial(
    tool_name: Any,
    tool_input: Any,
    *,
    caller_role: Any,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
) -> str | None:
    """Return the HARD DENY reason when a Pup/Reviewer/Worker touches a fenced zone.

    ``None`` for every non-Pup role, for tools without a path/command surface,
    and for clean calls. Fail-closed: any hit yields a reason string the caller
    turns into a Tier-3 deny.
    """
    role = str(caller_role or "").strip().lower()
    if role not in PUP_ROLES:
        return None
    if not isinstance(tool_input, dict):
        return None
    low = str(tool_name or "").strip().lower()
    hit: str | None = None
    if low in _SHELL_TOOL_NAMES:
        command = ""
        for key in _SHELL_COMMAND_KEYS:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                command = val
                break
        hit = _shell_hit(command, env=env, cwd=cwd)
    elif low in _READ_FILE_TOOLS or low in _WRITE_FILE_TOOLS:
        for raw in _extract_paths(tool_input):
            hit = _path_hit(raw, cwd=cwd, env=env)
            if hit:
                break
    if not hit:
        return None
    label = _ZONE_LABELS.get(hit, "a fenced plugin zone")
    return (
        f"{label} is HARD DENY for role '{role}' "
        "(Gate 0 Zone fence, wolfeden-plugin-system-spec §6)"
    )


__all__ = [
    "PUP_ROLES",
    "ZONE_FENCE_RULE_ID",
    "home_root",
    "zone_b_root",
    "zone_c_root",
    "zone_d_root",
    "pup_zone_denial",
]