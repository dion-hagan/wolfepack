#!/usr/bin/env python3
"""Enforce the Monolith Freeze guardrail on a diff (wp-8zf.2, Retro #2 P1).

``packages/wolfeden/index.html`` (~71k lines) and ``packages/wolfeden/server.py``
(~36k lines) are frozen for new features: no new UI features or inline
``<script>`` / ``<style>`` code in ``index.html``, and no new HTTP route
handlers or business logic in ``server.py``. New UI belongs in
``packages/wolfeden/js/`` and ``packages/wolfeden/css/``; new backend routes
belong in extracted ``packages/wolfeden/*_routes.py`` / domain modules, with
only thin 2-5 line delegations left behind. Policy: repo ``CLAUDE.md`` §22.

The script inspects a unified diff and reports violations of that policy:

  net-growth          net (added - deleted) lines in a frozen file exceed its
                      limit: default +80 for index.html, +120 for server.py.
                      Shrinking a monolith is always fine (net <= limit passes).
  inline-js-function  a new top-level-style ``function name(...)`` definition
                      (<= 8 spaces of indent, the inline-``<script>``
                      convention) is added to index.html. A function removed
                      in the same diff does not count, so moves/refactors are
                      exempt; new JS belongs in packages/wolfeden/js/.
  inline-css          more than 30 CSS-looking added lines in index.html
                      (``property: value;`` declarations). This catches growth
                      of the existing inline ``<style>`` block, which has no
                      opening tag in the diff to anchor on.
  inline-style-block  a newly added inline ``<style>`` block (opening tag
                      added by the diff) contributes more than 40 added lines.
  new-route-branch    an added ``if/elif path == "/..."`` (or ``path.startswith``)
                      branch in server.py introduces a route literal that is
                      not deleted in the same diff. Condition tweaks that keep
                      the same literal are exempt; routes belong in extracted
                      ``*_routes.py`` modules.

Legitimate bugfixes that genuinely must touch core wiring may carry the
``[monolith-exception]`` marker in an added line of the diff (e.g. a code
comment, which travels with the commit/PR), or be run with ``--allow-override``;
violations are then downgraded to warnings and the run exits 0.

Usage:
    python scripts/check-monolith-freeze.py [--json] [--strict]
                                            [--allow-override]
                                            [--base REF | --staged | --diff-file PATH]
                                            [--max-index-html-net N]
                                            [--max-server-py-net N]
                                            [--max-inline-css N]
                                            [--max-style-block N]

Diff source (exactly one; default ``git diff HEAD``):
    --base REF       the committed branch diff ``git diff REF...HEAD``
                     (merge-base semantics, like a PR diff).
    --staged         ``git diff --cached`` (the index).
    --diff-file PATH read a pre-generated unified diff instead of calling git
                     (hermetic; used by tests/test_monolith_freeze.py).

Output (stdout, LF, deterministic):
    default  human-readable report: limits, frozen files touched with
             +added/-deleted/net stats, then VIOLATION / WARNING lines with
             guidance, then a RESULT line.
    --json   machine-readable report, schema ``monolith-freeze/v1``: every
             violation carries ``file``, ``rule``, ``line``, ``net_lines``,
             ``message``, ``guidance``, ``threshold`` and ``count``.

Exit codes:
    0  clean diff, warnings only, or every violation overridden.
    1  ``--strict`` and at least one violation remains.
    2  usage or IO error (unreadable diff file, bad ref, git failure); the
       message goes to stderr as ``check-monolith-freeze: <msg>``, never a
       traceback, never silent empty output.

Zero dependencies (stdlib only). The parser is importable and returns plain
data (see ``parse_diff``) so other scripts can reuse it; the filename is
hyphenated, so load it with ``importlib.util.spec_from_file_location``.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

# --- Policy constants (repo CLAUDE.md section 22) --------------------------

INDEX_HTML = "packages/wolfeden/index.html"
SERVER_PY = "packages/wolfeden/server.py"

#: Net (added - deleted) line growth allowed in index.html per diff.
MAX_INDEX_HTML_NET_LINES = 80
#: Net (added - deleted) line growth allowed in server.py per diff.
MAX_SERVER_PY_NET_LINES = 120
#: CSS-looking (``property: value;``) added lines allowed in index.html.
MAX_INLINE_CSS_ADDED_LINES = 30
#: Added lines allowed in a newly added inline ``<style>`` block.
MAX_INLINE_STYLE_BLOCK_LINES = 40
#: Marker that downgrades violations to warnings (commit/PR exception note).
EXCEPTION_MARKER = "[monolith-exception]"

# --- Guidance strings (kept ASCII; appended to every finding) --------------

GUIDANCE_NET_INDEX = (
    "New UI features belong in packages/wolfeden/js/ and packages/wolfeden/css/, "
    "loaded from index.html by thin <script src> / <link> tags; keep index.html "
    "edits to boot wiring only."
)
GUIDANCE_NET_SERVER = (
    "New HTTP route handlers and business logic belong in extracted "
    "packages/wolfeden/*_routes.py or domain modules; server.py keeps only thin "
    "2-5 line delegations (the _channels_routes.handle_* pattern)."
)
GUIDANCE_INLINE_FUNC = (
    "Move the function to packages/wolfeden/js/<feature>.js and load it from "
    'index.html with a <script src="/js/<feature>.js"></script> tag.'
)
GUIDANCE_INLINE_CSS = (
    "Move the CSS to packages/wolfeden/css/<feature>.css and load it from "
    'index.html with a <link rel="stylesheet" href="/css/<feature>.css"> tag.'
)
GUIDANCE_ROUTE = (
    "Move the handler body to packages/wolfeden/<area>_routes.py and leave a "
    "thin delegation call in server.py (see channels_routes.py)."
)
GUIDANCE_EXCEPTION = (
    "Legitimate core-wiring fixes may carry a [monolith-exception] note in the "
    "change (e.g. a code comment) or be run with --allow-override; the reviewer "
    "records the decision in the PR body."
)

GUIDANCE_BY_FILE = {INDEX_HTML: GUIDANCE_NET_INDEX, SERVER_PY: GUIDANCE_NET_SERVER}

# --- Diff / rule regexes ----------------------------------------------------

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
#: Top-level-style function definition: <= 8 spaces/tabs of indent (the
#: inline-<script> convention in index.html), ``function name(`` or
#: ``async function name(``.
_FUNC_DEF_RE = re.compile(
    r"^[ \t]{0,8}(?:async[ \t]+)?function[ \t]+([A-Za-z_$][A-Za-z0-9_$]*)[ \t]*\("
)
#: ``if/elif path == "/..."``, ``path.startswith("/...")``, ``path in ("/...", ...)``,
#: or ``if/elif method == "..." and path == "/..."`` route branch.
_ROUTE_BRANCH_RE = re.compile(
    r"""^[ \t]*(?:if|elif)[ \t]+(?:method[ \t]*==[ \t]*(?:\"[^\"]+\"|'[^']+')[ \t]+and[ \t]+)?path[ \t]*(?:==|\.startswith\(|in[ \t]*[\(\[])[ \t]*(\"[^\"]+\"|'[^']+')"""
)
#: A CSS declaration line: ``property: value;`` (heuristic; JS object literals
#: end members with commas, so they do not match).
_CSS_DECL_RE = re.compile(r"^[ \t]*[A-Za-z-]+[ \t]*:[^;{}]+;[ \t]*$")
_STYLE_OPEN_RE = re.compile(r"^[ \t]*<style[\s>]")
_STYLE_CLOSE_RE = re.compile(r"^[ \t]*</style[\s>]")


class MonolithFreezeError(Exception):
    """Fatal, user-facing problem (bad diff source, git failure)."""


class FileDiff:
    """One file section of a unified diff: added/deleted lines, in order."""

    def __init__(self, path: str) -> None:
        self.path = path
        #: (new-file line number, line content without the leading ``+``).
        self.added: list[tuple[int, str]] = []
        #: Line content without the leading ``-``.
        self.deleted: list[str] = []

    @property
    def added_count(self) -> int:
        return len(self.added)

    @property
    def deleted_count(self) -> int:
        return len(self.deleted)

    @property
    def net_lines(self) -> int:
        return self.added_count - self.deleted_count


def _strip_diff_path(raw: str, mark: str) -> str:
    """Normalize a ``---``/``+++`` path to a repo-relative posix path.

    Strips the ``a/`` / ``b/`` prefix (or ``../`` chains from subdirectory
    runs) and passes ``/dev/null`` through unchanged.
    """
    path = raw.strip()
    if path == "/dev/null":
        return "/dev/null"
    if path.startswith(mark + "/"):
        path = path[len(mark) + 1:]
    while path.startswith("../"):
        path = path[3:]
    return path


def parse_diff(text: str) -> list[FileDiff]:
    """Parse a unified diff into per-file add/delete records (lenient).

    Understands the constructs git emits: ``diff --git`` sections, ``---`` /
    ``+++`` headers (``/dev/null`` for pure adds/deletes), ``@@`` hunk
    headers, context/add/delete lines, ``\\ No newline`` markers, renames and
    binary notices (ignored). Hunk line counts are not validated; line
    numbers are tracked from the ``+new_start`` hunk header so findings can
    cite the new-file line.
    """
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    old_path: str | None = None
    in_hunk = False
    new_lineno = 0
    for raw in text.split("\n"):
        line = raw.rstrip("\r")
        if line.startswith("diff --git "):
            cur = None
            old_path = None
            in_hunk = False
            continue
        if line.startswith("@@"):
            in_hunk = True
            match = _HUNK_RE.match(line)
            if match:
                new_lineno = int(match.group(2))
            continue
        if not in_hunk:
            if line.startswith("--- "):
                old_path = _strip_diff_path(line[4:], "a")
                continue
            if line.startswith("+++ "):
                new_path = _strip_diff_path(line[4:], "b")
                path = old_path if new_path == "/dev/null" else new_path
                if path and path != "/dev/null":
                    cur = FileDiff(path)
                    files.append(cur)
                continue
            # index / mode / similarity / rename from-to / Binary notices.
            continue
        # Hunk body.
        if line.startswith("+"):
            if cur is not None:
                cur.added.append((new_lineno, line[1:]))
            new_lineno += 1
        elif line.startswith("-"):
            if cur is not None:
                cur.deleted.append(line[1:])
        elif line.startswith("\\"):
            continue  # "\ No newline at end of file"
        else:
            new_lineno += 1  # context line (or the empty line git may emit)
    return files


def _route_literal(match: re.Match) -> str:
    """Extract the path literal (quotes stripped) from a route-branch match."""
    return match.group(1)[1:-1]


def _violation(file: str, rule: str, line: int | None, message: str,
               guidance: str, net_lines: int, threshold: int | None,
               count: int | None) -> dict:
    return {
        "file": file,
        "rule": rule,
        "line": line,
        "message": message,
        "guidance": guidance,
        "net_lines": net_lines,
        "threshold": threshold,
        "count": count,
    }


def _scan_net_growth(fd: FileDiff, limit: int) -> list[dict]:
    if fd.net_lines <= limit:
        return []
    return [
        _violation(
            fd.path,
            "net-growth",
            None,
            f"net +{fd.net_lines} lines exceeds the +{limit} limit "
            f"(+{fd.added_count} added / -{fd.deleted_count} deleted)",
            GUIDANCE_BY_FILE[fd.path],
            fd.net_lines,
            limit,
            None,
        )
    ]


def _scan_index_html(fd: FileDiff, args) -> list[dict]:
    """Content rules for index.html: inline functions, CSS lines, style blocks."""
    found: list[dict] = []

    # New top-level-style function definitions (names removed in the same diff
    # are moves/refactors and are exempt).
    deleted_func_names = set()
    for deleted_text in fd.deleted:
        match = _FUNC_DEF_RE.match(deleted_text)
        if match:
            deleted_func_names.add(match.group(1))
    for lineno, text in fd.added:
        match = _FUNC_DEF_RE.match(text)
        if match and match.group(1) not in deleted_func_names:
            found.append(
                _violation(
                    fd.path,
                    "inline-js-function",
                    lineno,
                    f"new inline JS function '{match.group(1)}()' added to "
                    f"index.html at line {lineno} (top-level convention: "
                    "<= 8 spaces of indent)",
                    GUIDANCE_INLINE_FUNC,
                    fd.net_lines,
                    None,
                    1,
                )
            )

    # CSS-looking added lines anywhere in index.html (catches growth of the
    # existing inline <style> block, which the diff gives no opening tag for).
    css_count = sum(1 for _lineno, text in fd.added if _CSS_DECL_RE.match(text))
    if css_count > args.max_inline_css:
        found.append(
            _violation(
                fd.path,
                "inline-css",
                None,
                f"{css_count} CSS-looking added lines in index.html exceed the "
                f"{args.max_inline_css}-line limit (inline CSS belongs in "
                "packages/wolfeden/css/)",
                GUIDANCE_INLINE_CSS,
                fd.net_lines,
                args.max_inline_css,
                css_count,
            )
        )

    # Newly added inline <style> blocks (opening tag added by this diff).
    in_block = False
    block_start = 0
    block_count = 0

    def _close_block() -> None:
        nonlocal in_block
        in_block = False
        if block_count > args.max_style_block:
            found.append(
                _violation(
                    fd.path,
                    "inline-style-block",
                    block_start,
                    f"new inline <style> block at line {block_start} adds "
                    f"{block_count} lines (> {args.max_style_block}) - extract "
                    "to packages/wolfeden/css/",
                    GUIDANCE_INLINE_CSS,
                    fd.net_lines,
                    args.max_style_block,
                    block_count,
                )
            )

    for lineno, text in fd.added:
        if not in_block:
            if _STYLE_OPEN_RE.match(text):
                in_block = True
                block_start = lineno
                block_count = 1
                if _STYLE_CLOSE_RE.match(text):
                    _close_block()
        else:
            block_count += 1
            if _STYLE_CLOSE_RE.match(text):
                _close_block()
    if in_block:
        # Unterminated at the end of the diff: judge what was added anyway.
        _close_block()
    return found


def _scan_server_py(fd: FileDiff, args) -> list[dict]:
    """Content rule for server.py: new route branches added directly."""
    found: list[dict] = []
    deleted_literals = set()
    for deleted_text in fd.deleted:
        match = _ROUTE_BRANCH_RE.match(deleted_text)
        if match:
            deleted_literals.add(_route_literal(match))
    for lineno, text in fd.added:
        match = _ROUTE_BRANCH_RE.match(text)
        if not match:
            continue
        literal = _route_literal(match)
        if literal in deleted_literals:
            continue  # condition tweak on an existing route: same literal
        found.append(
            _violation(
                fd.path,
                "new-route-branch",
                lineno,
                f"new route branch '{literal}' added directly to server.py at "
                f"line {lineno}",
                GUIDANCE_ROUTE,
                fd.net_lines,
                None,
                1,
            )
        )
    return found


def build_report(files: list[FileDiff], args, diff_source: str) -> dict:
    """Apply the freeze rules to a parsed diff and build the report dict."""
    thresholds = {
        INDEX_HTML: args.max_index_html_net,
        SERVER_PY: args.max_server_py_net,
    }
    marker_found = any(
        EXCEPTION_MARKER in text for fd in files for _lineno, text in fd.added
    )

    violations: list[dict] = []
    frozen_touched: list[FileDiff] = []
    for fd in files:
        if fd.path not in thresholds:
            continue
        frozen_touched.append(fd)
        limit = thresholds[fd.path]
        violations.extend(_scan_net_growth(fd, limit))
        if fd.path == INDEX_HTML:
            violations.extend(_scan_index_html(fd, args))
        elif fd.path == SERVER_PY:
            violations.extend(_scan_server_py(fd, args))

    frozen_touched.sort(key=lambda f: f.path)
    violations.sort(
        key=lambda v: (v["file"], v["rule"], v["line"] if v["line"] is not None else 0)
    )

    override_reason = None
    if args.allow_override:
        override_reason = "--allow-override flag"
    elif marker_found:
        override_reason = f"exception marker {EXCEPTION_MARKER} present in the diff"
    warnings: list[dict] = []
    if override_reason and violations:
        warnings = [dict(v, override=override_reason) for v in violations]
        violations = []

    exit_code = 1 if (args.strict and violations) else 0
    return {
        "schema": "monolith-freeze/v1",
        "diff_source": diff_source,
        "strict": bool(args.strict),
        "override": override_reason,
        "exception_marker_found": marker_found,
        "ok": not violations,
        "exit_code": exit_code,
        "counts": {"violations": len(violations), "warnings": len(warnings)},
        "thresholds": thresholds,
        "frozen_files": [
            {
                "file": fd.path,
                "added": fd.added_count,
                "deleted": fd.deleted_count,
                "net_lines": fd.net_lines,
                "threshold": thresholds[fd.path],
            }
            for fd in frozen_touched
        ],
        "violations": violations,
        "warnings": warnings,
    }


def render_text(report: dict) -> str:
    """Render the report dict as the human-readable (LF) text report."""
    lines = ["monolith-freeze: Monolith Freeze guardrail (wp-8zf.2)"]
    lines.append(f"  diff source: {report['diff_source']}")
    th = report["thresholds"]
    lines.append(
        f"  limits: {INDEX_HTML} net <= +{th[INDEX_HTML]}; "
        f"{SERVER_PY} net <= +{th[SERVER_PY]}"
    )
    lines.append("")
    if report["frozen_files"]:
        lines.append("Frozen files touched by this diff:")
        for entry in report["frozen_files"]:
            lines.append(
                f"  {entry['file']}  +{entry['added']} / -{entry['deleted']}  "
                f"net {entry['net_lines']:+d} (limit +{entry['threshold']})"
            )
    else:
        lines.append("No frozen monolith file is touched by this diff.")
    lines.append("")
    for v in report["violations"]:
        loc = f" line {v['line']}" if v["line"] is not None else ""
        lines.append(f"VIOLATION {v['file']}{loc} [{v['rule']}] {v['message']}")
        lines.append(f"  guidance: {v['guidance']}")
    for w in report["warnings"]:
        loc = f" line {w['line']}" if w["line"] is not None else ""
        lines.append(
            f"WARNING {w['file']}{loc} [{w['rule']}] {w['message']} "
            f"(overridden: {w['override']})"
        )
        lines.append(f"  guidance: {w['guidance']}")
    if report["warnings"] and not report["violations"]:
        lines.append(f"  note: {GUIDANCE_EXCEPTION}")
    if not report["violations"] and not report["warnings"]:
        lines.append("OK: no monolith freeze violations.")
    lines.append("")
    mode = "strict" if report["strict"] else "warn-only"
    verdict = "FAIL" if report["exit_code"] else "PASS"
    lines.append(
        f"RESULT: {report['counts']['violations']} violation(s), "
        f"{report['counts']['warnings']} warning(s) - {mode}: {verdict} "
        f"(exit {report['exit_code']})"
    )
    return "\n".join(lines) + "\n"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _acquire_diff(args):
    """Return (diff_text, source_label) for the configured diff source."""
    if args.diff_file:
        path = Path(args.diff_file)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise MonolithFreezeError(
                f"cannot read --diff-file {args.diff_file}: {exc}"
            ) from exc
        return text, f"diff-file:{args.diff_file}"
    cmd = ["git", "-C", str(_repo_root()), "diff"]
    if args.staged:
        cmd.append("--cached")
        label = "git diff --cached"
    elif args.base:
        cmd.append(f"{args.base}...HEAD")
        label = f"git diff {args.base}...HEAD"
    else:
        cmd.append("HEAD")
        label = "git diff HEAD"
    try:
        proc = subprocess.run(cmd, capture_output=True)
    except OSError as exc:
        raise MonolithFreezeError(f"git failed to start: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise MonolithFreezeError(f"{label} failed (exit {proc.returncode}): {err}")
    return proc.stdout.decode("utf-8", "replace"), label


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="check-monolith-freeze.py",
        description=(
            "Enforce the Monolith Freeze guardrail on packages/wolfeden/index.html "
            "and packages/wolfeden/server.py (repo CLAUDE.md section 22)."
        ),
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--base",
        metavar="REF",
        help="check the committed branch diff git diff <ref>...HEAD (PR-style)",
    )
    source.add_argument(
        "--staged",
        action="store_true",
        help="check the staged diff (git diff --cached)",
    )
    source.add_argument(
        "--diff-file",
        metavar="PATH",
        help="read a pre-generated unified diff instead of calling git (hermetic)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="emit the machine-readable JSON report",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 on violations (default: report violations but exit 0)",
    )
    parser.add_argument(
        "--allow-override",
        action="store_true",
        help="downgrade violations to warnings (legitimate exception)",
    )
    parser.add_argument(
        "--max-index-html-net",
        type=int,
        default=MAX_INDEX_HTML_NET_LINES,
        metavar="N",
        help=f"net line growth limit for {INDEX_HTML} (default {MAX_INDEX_HTML_NET_LINES})",
    )
    parser.add_argument(
        "--max-server-py-net",
        type=int,
        default=MAX_SERVER_PY_NET_LINES,
        metavar="N",
        help=f"net line growth limit for {SERVER_PY} (default {MAX_SERVER_PY_NET_LINES})",
    )
    parser.add_argument(
        "--max-inline-css",
        type=int,
        default=MAX_INLINE_CSS_ADDED_LINES,
        metavar="N",
        help=(
            "CSS-looking added lines limit in index.html "
            f"(default {MAX_INLINE_CSS_ADDED_LINES})"
        ),
    )
    parser.add_argument(
        "--max-style-block",
        type=int,
        default=MAX_INLINE_STYLE_BLOCK_LINES,
        metavar="N",
        help=(
            "added-lines limit for a new inline <style> block in index.html "
            f"(default {MAX_INLINE_STYLE_BLOCK_LINES})"
        ),
    )
    return parser


def main(argv=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        try:
            # Deterministic LF output on every platform (repo convention).
            stream.reconfigure(newline="\n", encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass

    for name, value in (
        ("--max-index-html-net", args.max_index_html_net),
        ("--max-server-py-net", args.max_server_py_net),
        ("--max-inline-css", args.max_inline_css),
        ("--max-style-block", args.max_style_block),
    ):
        if value < 0:
            print(f"check-monolith-freeze: {name} must be >= 0 (got {value})",
                  file=sys.stderr)
            return 2

    try:
        text, source = _acquire_diff(args)
    except MonolithFreezeError as exc:
        print(f"check-monolith-freeze: {exc}", file=sys.stderr)
        return 2

    files = parse_diff(text)
    report = build_report(files, args, source)
    if args.as_json:
        sys.stdout.write(json.dumps(report, indent=2) + "\n")
    else:
        sys.stdout.write(render_text(report))
    return report["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())