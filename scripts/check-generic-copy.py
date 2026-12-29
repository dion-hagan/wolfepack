#!/usr/bin/env python3
"""Enforce the Copy Hygiene gate on user-facing copy (wp-pi2.4, v1.5.0 Phase 4).

WolfePack ships on whatever hardware the operator brings ("Bring Your Own
Compute"): the UI, guide copy, runtime messages and templates must name
hardware *classes* ("local GPU", "Primary Local GPU", "48 GB class node",
"LAN Compute node"), never one owner's machine (a specific RTX 5090, an
Apple M4 Pro), a personal drive layout, or a private app name. This gate
scans the user-facing trees and fails on banned copy so regressions cannot
silently ship.

Banned pattern categories (all case-insensitive; rule ids below):

  single_hardware_name   one owner's machine or its jargon:
                         ``RTX 5090`` / ``RTX5090``, ``Apple M4`` /
                         ``Apple M4 Pro`` / ``M4 Pro``, ``48 GB unified``,
                         ``32 GB VRAM``, ``Slot 2 KV thrash``.
  personal_drive_path    a personal drive layout: ``<Letter>:\\Basalt\\``,
                         ``C:\\Users\\Dion\\``, ``C:/Users/Dion/``.
  private_app_name       a private app name used as a worked example:
                         ``beatstash``, ``dual-video-wall``.

Scanned roots (relative to ``--root``, default the repo root):

  packages/wolfeden/   .html .js .css .py
  packages/howl/       .go
  templates/           .md .json .yaml .yml .txt
  scripts/             .py .ps1 .sh

Excluded (never scanned, also honoured for explicit ``--paths``):

  docs/retros/  docs/wiki/  docs/benchmarks/  docs/strategy/
  tests/ (any directory named ``tests`` at any level)  benchmarks/
  packages/packrun/runs/
  ``*_test.go`` files
  ``__pycache__``/``.git``/``node_modules`` junk directories
  the ALLOWED_FILES compat/contract list below (by relative path, with a
  reason) - this is an explicit, auditable allowlist, never a blanket ignore.

ALLOWED_FILES (compat / legacy / RFC-contract files whose banned names ARE
the contract):

  scripts/m4-lan-server.py            deprecated backward-compat wrapper; its
                                      historical M4 Pro recipe is pinned by
                                      tests/test_m4_lan_compute.py.
  scripts/bench-lan-vs-5090.py        legacy benchmark harness; the
                                      5090-vs-LAN profile names are its
                                      contract.
  scripts/check-generic-copy.py       this gate; the pattern definitions live
                                      here.
  scripts/relay-inventory-probe.py    rented RunPod/RTX 5090 pilot (wp-1j5.6)
                                      inventory probe.
  packages/wolfeden/runpod_hook.py    rented RunPod/RTX 5090 pilot RFC
                                      contract (wp-1j5.10).
  packages/wolfeden/rented_node_lifecycle.py
                                      rented RunPod/RTX 5090 pilot RFC
                                      contract (budget guardrails/teardown).
  packages/wolfeden/remote_basalt_adapter.py
                                      rented RunPod/RTX 5090 pilot RFC
                                      contract (wp-1j5.7 inference adapter).
  packages/wolfeden/remote_node_registry.py
                                      rented_gpu class docs use the RunPod
                                      RTX 5090 pilot as the worked example.

Inline scoped allowlist markers (recognised identically in every language -
the token is searched anywhere on the line, so ``#``, ``//`` and ``<!-- -->``
comment forms all work):

  copy-hygiene:allow-start ... copy-hygiene:allow-end
      Everything between the pair is allowed. Use for Reference Hardware
      Examples and starter-preset blocks (HARDWARE_PRESETS,
      DEFAULT_M4_PROFILE, guide "Reference Hardware Examples" sections).
      A block left unterminated is allowed to end of file.
  copy-hygiene:allow
      Same-line marker: allows banned copy on that one line. Use for explicit
      backward-compat alias lines and reference defaults whose exact text is
      pinned by tests or existing configs.

One violation is recorded per (file, line, rule): the earliest-declared
pattern for that rule wins, so ``Apple M4 Pro`` (matching two patterns in
``single_hardware_name``) is reported once.

Usage:
    python scripts/check-generic-copy.py [--root DIR] [--strict] [--json]
                                          [--paths REL_PATH ...]

    --root DIR   scan root (default: this repo's root). Missing scan roots
                 under it are skipped, so fixture trees need not contain all
                 four.
    --strict     exit 1 when any violation remains (default: report and
                 exit 0).
    --json       emit the machine-readable report instead of the text report.
    --paths ...  scan only these root-relative paths (files or directories;
                 both ``/`` and ``\\`` accepted). Exclusions and ALLOWED_FILES
                 still apply. Missing paths or paths escaping the root are a
                 usage error (exit 2).

Output (stdout, LF, deterministic):
    default  human-readable report: root, scope, rules, scanned count, then
             VIOLATION lines with match, snippet and guidance, then a RESULT
             line.
    --json   machine-readable report, schema ``generic-copy/v1``: ``ok``,
             ``strict``, ``exit_code``, ``root``, ``scope``, ``scanned_files``,
             ``allowlist_skipped`` and ``violations[]`` where every violation
             carries ``file``, ``line``, ``rule``, ``match`` and ``snippet``.

Exit codes:
    0  clean, or violations reported without --strict.
    1  ``--strict`` and at least one violation.
    2  usage or IO error (bad path, unreadable file); the message goes to
       stderr as ``check-generic-copy: <msg>``, never a traceback.

Zero dependencies (stdlib only).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath

# --- Policy constants --------------------------------------------------------

#: (root-relative directory, scanned file extensions) - the user-facing trees.
SCAN_ROOTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("packages/wolfeden", (".html", ".js", ".css", ".py")),
    ("packages/howl", (".go",)),
    ("templates", (".md", ".json", ".yaml", ".yml", ".txt")),
    ("scripts", (".py", ".ps1", ".sh")),
)

#: Root-relative directory prefixes that are never user-facing copy.
EXCLUDED_DIR_PREFIXES: tuple[str, ...] = (
    "docs/retros/",
    "docs/wiki/",
    "docs/benchmarks/",
    "docs/strategy/",
    "tests/",
    "benchmarks/",
    "packages/packrun/runs/",
)

#: Directory names excluded at any level (defensive; ``tests/`` above covers
#: the repo root, this covers nested test fixtures too).
EXCLUDED_DIR_NAMES: frozenset[str] = frozenset({"tests"})

#: File-name suffixes that are test fixtures, never shipped copy.
EXCLUDED_FILE_SUFFIXES: tuple[str, ...] = ("_test.go",)

#: Junk directories that are never scanned (bytecode caches carry stale
#: strings from source that has since been cleaned; VCS/dependency trees are
#: not user-facing copy).
JUNK_DIR_NAMES: frozenset[str] = frozenset(
    {"__pycache__", ".git", "node_modules", ".venv", "venv"}
)

#: Compat / legacy / RFC-contract files where the banned names ARE the
#: contract. Keyed by root-relative posix path; the value is the public
#: reason. This list is deliberately explicit and small - adding a file here
#: is a reviewable decision, never a way to silence the gate broadly.
ALLOWED_FILES: dict[str, str] = {
    "scripts/m4-lan-server.py":
        "deprecated backward-compat wrapper; its historical M4 Pro recipe is "
        "pinned by tests/test_m4_lan_compute.py",
    "scripts/bench-lan-vs-5090.py":
        "legacy benchmark harness; the 5090-vs-LAN profile names are its "
        "contract",
    "scripts/check-generic-copy.py":
        "this gate; the banned-pattern definitions live here",
    "scripts/relay-inventory-probe.py":
        "rented RunPod/RTX 5090 pilot (wp-1j5.6) inventory probe",
    "packages/wolfeden/runpod_hook.py":
        "rented RunPod/RTX 5090 pilot RFC contract (wp-1j5.10)",
    "packages/wolfeden/rented_node_lifecycle.py":
        "rented RunPod/RTX 5090 pilot RFC contract (budget guardrails & "
        "teardown)",
    "packages/wolfeden/remote_basalt_adapter.py":
        "rented RunPod/RTX 5090 pilot RFC contract (wp-1j5.7 inference "
        "adapter)",
    "packages/wolfeden/remote_node_registry.py":
        "rented_gpu class docs use the RunPod RTX 5090 pilot as the worked "
        "example",
}

#: Inline marker tokens (searched anywhere on the line, so ``#``, ``//`` and
#: ``<!-- -->`` comment forms behave identically).
_BLOCK_START_RE = re.compile(r"copy-hygiene:allow-start\b")
_BLOCK_END_RE = re.compile(r"copy-hygiene:allow-end\b")
#: A bare single-line marker: not ``-start`` / ``-end``.
_SINGLE_RE = re.compile(r"copy-hygiene:allow\b(?!-)")

#: Banned pattern categories: rule id -> (guidance, compiled patterns).
#: Declaration order is deterministic: the earliest pattern that matches a
#: line is the one reported for that rule.
RULES: tuple[tuple[str, str, tuple[re.Pattern, ...]], ...] = (
    (
        "single_hardware_name",
        "Name the hardware class, not one machine (e.g. 'local GPU', "
        "'Primary Local GPU', '48 GB class node', 'LAN Compute node'). Keep "
        "exact reference examples inside copy-hygiene:allow-start / "
        "copy-hygiene:allow-end markers or an ALLOWED_FILES entry.",
        (
            re.compile(r"\bRTX\s*5090\b", re.IGNORECASE),
            re.compile(r"\bApple\s+M4(?:\s+Pro)?\b", re.IGNORECASE),
            re.compile(r"\bM4\s+Pro\b", re.IGNORECASE),
            re.compile(r"\b48\s*GB\s+unified\b", re.IGNORECASE),
            re.compile(r"\b32\s*GB\s+VRAM\b", re.IGNORECASE),
            re.compile(r"\bSlot\s*2\s+KV\s+thrash\b", re.IGNORECASE),
        ),
    ),
    (
        "personal_drive_path",
        "Use repo-relative paths, %USERPROFILE%, $HOME or an env var - never "
        "a personal drive layout.",
        (
            re.compile(r"[A-Z]:\\Basalt\\", re.IGNORECASE),
            re.compile(r"C:\\Users\\Dion\\", re.IGNORECASE),
            re.compile(r"C:/Users/Dion/", re.IGNORECASE),
        ),
    ),
    (
        "private_app_name",
        "Use a generic example app name ('my-app', 'acme-app') in "
        "user-facing copy, comments and fixtures.",
        (
            re.compile(r"\bbeatstash\b", re.IGNORECASE),
            re.compile(r"\bdual-video-wall\b", re.IGNORECASE),
        ),
    ),
)

#: Snippet truncation width in the report.
_SNIPPET_WIDTH = 200


class CopyHygieneError(Exception):
    """Fatal, user-facing problem (bad path, unreadable file)."""


# --- File discovery ----------------------------------------------------------


def _to_posix_rel(raw: str) -> str:
    """Normalize a user-supplied path to a root-relative posix path."""
    text = str(raw).replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text


def _is_excluded_dir(rel_dir: str) -> bool:
    """True when a root-relative directory (posix, no trailing slash) is out
    of scope: an excluded prefix, or a directory named ``tests`` at any level."""
    if not rel_dir:
        return False
    with_slash = rel_dir + "/"
    if any(with_slash.startswith(p) for p in EXCLUDED_DIR_PREFIXES):
        return True
    return any(part in EXCLUDED_DIR_NAMES for part in rel_dir.split("/"))


#: Binary file extensions skipped when walking explicit --paths directories.
BINARY_FILE_SUFFIXES: frozenset[str] = frozenset({
    ".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".a", ".lib",
    ".pyc", ".pyo", ".pyd", ".whl", ".zip", ".gz", ".tar", ".7z",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp",
    ".pdf", ".woff", ".woff2", ".ttf", ".eot", ".mp3", ".mp4", ".wav",
    ".db", ".sqlite", ".sqlite3",
})


def _is_excluded_file(rel_path: str) -> bool:
    """True for test fixtures, compiled binaries, and ALLOWED_FILES entries."""
    if rel_path in ALLOWED_FILES:
        return True
    if PurePosixPath(rel_path).suffix.lower() in BINARY_FILE_SUFFIXES:
        return True
    return any(rel_path.endswith(s) for s in EXCLUDED_FILE_SUFFIXES)


def _scan_root_files(root: Path, root_rel: str, extensions: tuple[str, ...]) -> list[str]:
    """Walk one scan root and return sorted, root-relative posix file paths."""
    base = root / root_rel
    found: list[str] = []
    exts = set(extensions)
    for dirpath, dirnames, filenames in os.walk(base):
        rel_dir = _to_posix_rel(os.path.relpath(dirpath, root))
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in JUNK_DIR_NAMES and not _is_excluded_dir(
                d if not rel_dir or rel_dir == "." else f"{rel_dir}/{d}"
            )
        )
        for name in sorted(filenames):
            rel = f"{rel_dir}/{name}" if rel_dir and rel_dir != "." else name
            if PurePosixPath(name).suffix.lower() not in exts:
                continue
            if _is_excluded_file(rel):
                continue
            found.append(rel)
    return found


def iter_scan_files(root: Path, paths: list[str] | None = None) -> list[str]:
    """Return the sorted list of root-relative posix paths to scan.

    With ``paths`` (root-relative files or directories, normalized by the
    caller) only those are considered; exclusion and ALLOWED_FILES rules
    still apply, and directories are walked with the normal extension filter.
    """
    if paths is None:
        files: list[str] = []
        for root_rel, extensions in SCAN_ROOTS:
            if (root / root_rel).is_dir():
                files.extend(_scan_root_files(root, root_rel, extensions))
        return sorted(files)

    out: list[str] = []
    for rel in paths:
        target = root / PurePosixPath(rel)
        if target.is_dir():
            # Explicit directory: walk it like a scan root, honours every
            # exclusion (the extension filter does not apply - the caller
            # named the directory on purpose). An explicitly named excluded
            # directory is skipped entirely, like the root walk skips it.
            if _is_excluded_dir(rel):
                continue
            for dirpath, dirnames, filenames in os.walk(target):
                rel_dir = _to_posix_rel(os.path.relpath(dirpath, root))
                dirnames[:] = sorted(
                    d for d in dirnames
                    if d not in JUNK_DIR_NAMES and not _is_excluded_dir(
                        d if not rel_dir or rel_dir == "." else f"{rel_dir}/{d}"
                    )
                )
                for name in sorted(filenames):
                    child = f"{rel_dir}/{name}" if rel_dir and rel_dir != "." else name
                    if _is_excluded_file(child):
                        continue
                    out.append(child)
        else:
            # Explicit file: exclusion and ALLOWED_FILES rules still apply
            # (the documented contract covers both forms).
            if _is_excluded_file(rel) or _is_excluded_dir(str(PurePosixPath(rel).parent)):
                continue
            out.append(rel)
    return sorted(set(out))


# --- Scanning ----------------------------------------------------------------


def _snippet(line: str) -> str:
    stripped = line.strip()
    if len(stripped) > _SNIPPET_WIDTH:
        return stripped[: _SNIPPET_WIDTH - 3] + "..."
    return stripped


def scan_text(rel_path: str, text: str) -> list[dict]:
    """Apply the rules to one file's text; return violation dicts (1-based
    line numbers, deterministic order: line, then rule declaration order)."""
    violations: list[dict] = []
    in_block = False
    for lineno, line in enumerate(text.split("\n"), start=1):
        has_start = _BLOCK_START_RE.search(line) is not None
        has_end = _BLOCK_END_RE.search(line) is not None
        if has_start or has_end:
            # Marker lines are never scanned. Start+end on one line toggles
            # nothing (a zero-length block); a lone start opens, a lone end
            # closes.
            if has_start and not has_end:
                in_block = True
            elif has_end and not has_start:
                in_block = False
            continue
        if in_block or _SINGLE_RE.search(line) is not None:
            continue
        for rule_id, _guidance, patterns in RULES:
            match = None
            for pattern in patterns:
                match = pattern.search(line)
                if match is not None:
                    break
            if match is not None:
                violations.append({
                    "file": rel_path,
                    "line": lineno,
                    "rule": rule_id,
                    "match": match.group(0),
                    "snippet": _snippet(line),
                })
    return violations


def scan_file(root: Path, rel_path: str) -> list[dict]:
    """Read one file and scan it. Raises CopyHygieneError on unreadable files."""
    try:
        raw = (root / PurePosixPath(rel_path)).read_bytes()
    except OSError as exc:
        raise CopyHygieneError(f"cannot read {rel_path}: {exc}") from exc
    return scan_text(rel_path, raw.decode("utf-8", "replace"))


# --- Report ------------------------------------------------------------------


def build_report(root: Path, files: list[str], strict: bool,
                 scope: str | None) -> dict:
    """Scan every file and build the report dict (exit code already applied)."""
    violations: list[dict] = []
    for rel in files:
        violations.extend(scan_file(root, rel))
    violations.sort(key=lambda v: (v["file"], v["line"], v["rule"]))
    exit_code = 1 if (strict and violations) else 0
    return {
        "schema": "generic-copy/v1",
        "strict": bool(strict),
        "ok": not violations,
        "exit_code": exit_code,
        "root": str(root),
        "scope": scope if scope is not None else "default-roots",
        "scanned_files": len(files),
        "allowlist_skipped": len(ALLOWED_FILES),
        "violations": violations,
    }


def render_text(report: dict) -> str:
    """Render the report dict as the human-readable (LF) text report."""
    lines = ["generic-copy: Copy Hygiene gate (wp-pi2.4)"]
    lines.append(f"  root: {report['root']}")
    lines.append(f"  scope: {report['scope']}")
    rules = ", ".join(
        f"{rule_id} ({len(patterns)} pattern{'s' if len(patterns) != 1 else ''})"
        for rule_id, _guidance, patterns in RULES
    )
    lines.append(f"  rules: {rules}")
    lines.append(f"  scanned: {report['scanned_files']} file(s)")
    lines.append("")
    if report["violations"]:
        guidance_by_rule = {rule_id: guidance for rule_id, guidance, _ in RULES}
        for v in report["violations"]:
            lines.append(
                f"VIOLATION {v['file']}:{v['line']} [{v['rule']}] "
                f"matched '{v['match']}'"
            )
            lines.append(f"  snippet: {v['snippet']}")
            lines.append(f"  guidance: {guidance_by_rule[v['rule']]}")
        lines.append("")
    else:
        lines.append(
            f"OK: no copy-hygiene violations across "
            f"{report['scanned_files']} scanned file(s)."
        )
        lines.append("")
    mode = "strict" if report["strict"] else "warn-only"
    verdict = "FAIL" if report["exit_code"] else "PASS"
    lines.append(
        f"RESULT: {len(report['violations'])} violation(s) - {mode}: {verdict} "
        f"(exit {report['exit_code']})"
    )
    return "\n".join(lines) + "\n"


# --- CLI ---------------------------------------------------------------------


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check-generic-copy.py",
        description=(
            "Enforce the Copy Hygiene gate: user-facing copy names hardware "
            "classes and generic apps, never one machine, a personal drive "
            "layout or a private app name (wp-pi2.4)."
        ),
    )
    parser.add_argument(
        "--root",
        metavar="DIR",
        help="scan root (default: this repo's root)",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 on violations (default: report violations but exit 0)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="emit the machine-readable JSON report",
    )
    parser.add_argument(
        "--paths",
        nargs="+",
        metavar="REL_PATH",
        help="scan only these root-relative paths (files or directories)",
    )
    return parser


def _resolve_paths(root: Path, raw_paths: list[str]) -> list[str]:
    """Normalize --paths entries; reject missing paths and root escapes."""
    resolved: list[str] = []
    for raw in raw_paths:
        rel = _to_posix_rel(raw)
        if not rel or rel.startswith("/") or rel == ".." or "/../" in f"/{rel}/":
            raise CopyHygieneError(
                f"--paths entry {raw!r} is not a root-relative path"
            )
        target = root / PurePosixPath(rel)
        if not target.exists():
            raise CopyHygieneError(f"--paths entry {raw!r} does not exist under {root}")
        resolved.append(rel)
    return resolved


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            # Deterministic LF output on every platform (repo convention).
            stream.reconfigure(newline="\n", encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    root = Path(args.root).resolve() if args.root else _repo_root()
    if not root.is_dir():
        print(f"check-generic-copy: --root {args.root} is not a directory",
              file=sys.stderr)
        return 2

    try:
        paths = _resolve_paths(root, args.paths) if args.paths else None
        files = iter_scan_files(root, paths)
        scope = paths if paths is not None else None
        report = build_report(root, files, args.strict, scope)
    except CopyHygieneError as exc:
        print(f"check-generic-copy: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        sys.stdout.write(render_text(report))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())