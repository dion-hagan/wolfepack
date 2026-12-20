#!/usr/bin/env python3
"""Print a compact, deterministic structural index of a source file.

Zero-dependency (stdlib only) indexer for agents: run it before reading a large
Python, HTML, or JavaScript file so you can Read only the targeted line ranges
instead of the whole file. Also importable for reuse by other scripts (for
example ``scripts/codeexec/__init__.py``); because the filename is hyphenated,
load it with ``importlib.util.spec_from_file_location``.

Usage:
    python scripts/source-index.py <path> [--lang auto|python|html|js|go]
                                          [--section NAME]
                                          [--filter PATTERN]
                                          [--max-lines N]

Output format (stdout, LF, deterministic, diffable):

  Python:
    # <posix/path> (<total lines> lines)
    DOC: <first non-empty docstring line, <= 120 chars>
    IMPORTS: mod1, mod2, ...          module-level imports, sorted, deduplicated
    <lineno>: NAME = <rhs>            top-level assignment (rhs <= 60 chars)
    <lineno>: NAME: <ann> = <rhs>     annotated assignment (no value: no "= rhs")
    <lineno>: def name(<args>) -> ret function ("async def" when applicable)
    <lineno>: class Name(<bases>)     class
      <lineno>: def method(...)       nested members, 2-space indent per level

  HTML:
    # <posix/path> (<total lines> lines)
    [BLOCKS]
    <start>-<end>: <style> (<N> lines)
    <lineno>: <script src="...">
    <start>-<end>: <script> (<N> lines)
    [LANDMARKS]
    <lineno>: <!-- Section Title -->
    <lineno>: <section id="projectsView">
    [SECTIONS]
    <start>-<end>: Section Banner Title
    [JS]
    <start>-<end>: function name(args)
    <start>-<end>: class Name
      <start>-<end>: method(args)
    <start>-<end>: const NAME = ...

  JavaScript:
    # <posix/path> (<total lines> lines)
    [SECTIONS]
    <start>-<end>: Section Banner Title
    [JS]
    <start>-<end>: function name(args)
    ...

Truncation limits: rhs and return annotations 60 chars, signatures 120,
class bases 80, docstring line 120; cut text ends with "...".

Failure contract: every problem raises SourceIndexError; the CLI prints
``source-index: error: <msg>`` to stderr, writes nothing to stdout, and exits
1 -- never a traceback, never silent empty output. Python, HTML, and JavaScript
are indexed; Go and other unsupported languages fail loudly.
"""
from __future__ import annotations

import argparse
import ast
import bisect
import re
import sys
from pathlib import Path

__all__ = [
    "SourceIndexError",
    "detect_language",
    "extract_python_index",
    "extract_js_index",
    "extract_html_index",
    "extract_index",
    "main",
]

PYTHON_SUFFIXES = frozenset({".py", ".pyi", ".pyw"})
HTML_SUFFIXES = frozenset({".html", ".htm"})
JS_SUFFIXES = frozenset({".js", ".mjs", ".cjs"})
GO_SUFFIXES = frozenset({".go"})

RHS_LIMIT = 60     # truncated right-hand sides and return annotations
ARGS_LIMIT = 120   # function signature text
BASES_LIMIT = 80   # class base list
DOC_LIMIT = 120    # module docstring first line

_SUPPORTED_LANG_ARGS = frozenset({"auto", "python", "html", "js", "javascript", "go"})

# JS keywords after which `/` starts a regex literal rather than division.
_JS_REGEX_PREV_KEYWORDS = frozenset({
    "return", "case", "throw", "typeof", "void", "delete", "in", "of",
    "instanceof", "new", "else", "do", "yield", "await",
})
_JS_REGEX_PREV_CHARS = frozenset("=([{,;:?!&|^+-*%<>~")

# Keywords that can look like `keyword(...) {` inside a class body.
_JS_CONTROL_KEYWORDS = frozenset({
    "if", "for", "while", "switch", "catch", "with", "return", "throw",
    "typeof", "delete", "void", "new", "else", "do", "try", "finally",
    "function", "class",
})

# HTML landmark tags and ID suffixes to capture for compact navigation.
_HTML_LANDMARK_TAGS = frozenset({
    "header", "nav", "main", "section", "aside", "footer", "dialog", "article",
})
_HTML_LANDMARK_ID_SUFFIXES = (
    "View", "Modal", "Drawer", "Panel", "Overlay", "Sheet", "Dialog",
    "Bar", "Header", "Footer", "Rail", "Card", "Nav", "Sidebar",
    "Workspace", "Section", "Board", "Page", "Stage", "Dock", "Banner",
    "Strip", "Inspector", "Composer", "Tray",
)

# Regexes for HTML blocks, landmarks, comments.
_HTML_TAG_BLOCK_RE = re.compile(
    r"<(style|script)\b([^>]*)>(.*?)</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_HTML_ATTR_SRC_RE = re.compile(r"""\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.IGNORECASE)
_HTML_OPEN_TAG_RE = re.compile(r"<([a-zA-Z][a-zA-Z0-9-]*)\b([^>]*)>", re.DOTALL)
_HTML_ATTR_ID_RE = re.compile(r"""\bid\s*=\s*(?:"([^"]+)"|'([^']+)')""", re.IGNORECASE)
_HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.DOTALL)

# Regexes for JS banners and declarations.
_JS_LINE_BANNER_RE = re.compile(r"^\s*//\s*[-=─━*]{2,}\s*(.+?)\s*[-=─━*]*\s*$")
_JS_BLOCK_BANNER_RE = re.compile(r"^\s*/\*\s*[-=─━*]{2,}\s*(.+?)\s*[-=─━*]*\s*\*/\s*$")
_JS_IIFE_OPEN_RE = re.compile(
    r"^\s*[;!]?\s*\(\s*(?:async\s+)?function(?:\s+([A-Za-z_$][\w$]*))?\s*\([^)]*\)\s*\{"
    r"|^\s*[;!]?\s*\(\s*(?:async\s+)?\([^)]*\)\s*=>\s*\{",
)
_JS_FN_DECL_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(async\s+)?function\s*(\*)?\s*([A-Za-z_$][\w$]*)\s*\(([^)]*)\)?",
)
_JS_CLASS_DECL_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?class\s+([A-Za-z_$][\w$]*)(?:\s+extends\s+([A-Za-z0-9_$.]+))?",
)
_JS_VAR_DECL_RE = re.compile(
    r"^\s*(?:export\s+)?(const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(.*)$",
)
_JS_WINDOW_ASSIGN_RE = re.compile(
    r"^\s*(window|globalThis)\.([A-Za-z_$][\w$]*)\s*=\s*(.*)$",
)
_JS_CLASS_METHOD_RE = re.compile(
    r"^\s*(static\s+)?(async\s+)?(get\s+|set\s+)?(\*)?\s*([A-Za-z_$#][\w$]*)\s*\(([^)]*)\)\s*\{",
)


class SourceIndexError(Exception):
    """Raised for every index failure; the CLI turns it into one stderr line."""


def _collapse(text: str) -> str:
    """Collapse every whitespace run (including newlines) to single spaces."""
    return " ".join(text.split())


def _truncate(text: str, limit: int) -> str:
    """Shorten to at most ``limit`` chars, appending ``...`` when cut."""
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def _fmt_range(start: int, end: int) -> str:
    """Format a 1-indexed line or inclusive start-end range."""
    return f"{start}-{end}" if end > start else str(start)


def _line_starts(text: str) -> list[int]:
    """Return 0-indexed char offsets of the start of each line."""
    starts = [0]
    pos = text.find("\n")
    while pos != -1:
        starts.append(pos + 1)
        pos = text.find("\n", pos + 1)
    return starts


def _offset_to_lineno(starts: list[int], offset: int) -> int:
    """Convert a 0-indexed character offset to a 1-indexed line number."""
    return bisect.bisect_right(starts, offset)


def detect_language(path: Path, source_head: str = "") -> str:
    """Return ``"python"``, ``"html"``, ``"js"``, ``"go"`` or ``"unknown"``.

    The file suffix wins; a Python/Node shebang or HTML doctype/root tag in
    ``source_head`` is the fallback for files without a recognised suffix.
    """
    suffix = Path(path).suffix.lower()
    if suffix in PYTHON_SUFFIXES:
        return "python"
    if suffix in HTML_SUFFIXES:
        return "html"
    if suffix in JS_SUFFIXES:
        return "js"
    if suffix in GO_SUFFIXES:
        return "go"
    if source_head:
        first_line = source_head.split("\n", 1)[0].lstrip()
        if first_line.startswith("#!"):
            low = first_line.lower()
            if "python" in low:
                return "python"
            if "node" in low or "deno" in low or "bun" in low:
                return "js"
        head_low = source_head.lstrip()[:256].lower()
        if head_low.startswith("<!doctype html") or head_low.startswith("<html"):
            return "html"
    return "unknown"


# ---------------------------------------------------------------------------
# Python indexer (stdlib ast)
# ---------------------------------------------------------------------------


def _format_function(node: ast.FunctionDef | ast.AsyncFunctionDef, indent: str = "") -> str:
    """One line for a function or async function definition."""
    kind = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    args = _truncate(_collapse(ast.unparse(node.args)), ARGS_LIMIT)
    line = f"{indent}{node.lineno}: {kind} {node.name}({args})"
    if node.returns is not None:
        ret = _truncate(_collapse(ast.unparse(node.returns)), RHS_LIMIT)
        line += f" -> {ret}"
    return line


def _format_class(node: ast.ClassDef, depth: int = 0) -> list[str]:
    """Header line for a class plus its nested methods/classes, indented."""
    indent = "  " * depth
    if node.bases:
        bases = _truncate(
            _collapse(", ".join(ast.unparse(base) for base in node.bases)),
            BASES_LIMIT,
        )
        header = f"{indent}{node.lineno}: class {node.name}({bases})"
    else:
        header = f"{indent}{node.lineno}: class {node.name}"
    lines = [header]
    for child in node.body:
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines.append(_format_function(child, indent + "  "))
        elif isinstance(child, ast.ClassDef):
            lines.extend(_format_class(child, depth + 1))
    return lines


def _target_names(target: ast.expr) -> list[str]:
    """Plain names from a simple assignment target, incl. tuple/list unpacks."""
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for element in target.elts:
            names.extend(_target_names(element))
        return names
    return []


def _format_assign(node: ast.Assign) -> list[str]:
    """One line per simple name bound by a top-level assignment."""
    rhs = _truncate(_collapse(ast.unparse(node.value)), RHS_LIMIT)
    lines = []
    for target in node.targets:
        for name in _target_names(target):
            lines.append(f"{node.lineno}: {name} = {rhs}")
    return lines


def _format_ann_assign(node: ast.AnnAssign) -> list[str]:
    """One line for a simple annotated assignment (with or without a value)."""
    if not isinstance(node.target, ast.Name):
        return []
    ann = _collapse(ast.unparse(node.annotation))
    if node.value is None:
        return [f"{node.lineno}: {node.target.id}: {ann}"]
    rhs = _truncate(_collapse(ast.unparse(node.value)), RHS_LIMIT)
    return [f"{node.lineno}: {node.target.id}: {ann} = {rhs}"]


def _collect_imports(tree: ast.Module) -> list[str]:
    """Module-level import roots, deduplicated and sorted (relative kept)."""
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add("." * node.level + (node.module or ""))
    return sorted(names)


def extract_python_index(source: str, display_path: str = "<string>") -> str:
    """Return the compact structural index for ``source`` (LF-terminated).

    Raises SourceIndexError when the source does not parse.
    """
    display = display_path.replace("\\", "/")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        where = f"{display}:{exc.lineno}" if exc.lineno else display
        raise SourceIndexError(f"{where}: syntax error: {exc.msg}") from exc
    except ValueError as exc:
        raise SourceIndexError(f"{display}: cannot parse source: {exc}") from exc

    lines = [f"# {display} ({len(source.splitlines())} lines)"]
    docstring = ast.get_docstring(tree)
    if docstring:
        for raw_line in docstring.splitlines():
            collapsed = _collapse(raw_line)
            if collapsed:
                lines.append(f"DOC: {_truncate(collapsed, DOC_LIMIT)}")
                break
    imports = _collect_imports(tree)
    if imports:
        lines.append(f"IMPORTS: {', '.join(imports)}")
    for node in tree.body:
        if isinstance(node, ast.Assign):
            lines.extend(_format_assign(node))
        elif isinstance(node, ast.AnnAssign):
            lines.extend(_format_ann_assign(node))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            lines.append(_format_function(node))
        elif isinstance(node, ast.ClassDef):
            lines.extend(_format_class(node))
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# JavaScript lexer & structural indexer (stdlib only)
# ---------------------------------------------------------------------------


def _scan_js_structure(
    lines: list[str],
) -> tuple[list[int], dict[tuple[int, int], int], dict[tuple[int, int], int], list[bool]]:
    """Scan JS lines tracking brace depth accurately across comments, strings, templates & regexes.

    Returns ``(line_start_depth, brace_close_lines, delim_close_lines, line_in_block)`` where:
    - ``line_start_depth[idx]`` is the delimiter depth at the start of 0-based line ``idx``
    - ``brace_close_lines[(open_line_1based, depth_before)]`` is the 1-based closing line of
      the outermost ``{ ... }`` opened at ``depth_before`` on ``open_line_1based``
    - ``delim_close_lines[(open_line_1based, depth_before)]`` is the 1-based closing line of
      the outermost ``{``, ``(``, or ``[`` opened at ``depth_before`` on ``open_line_1based``
    - ``line_in_block[idx]`` is True if line ``idx`` begins inside a block comment or template literal.
    """
    n_lines = len(lines)
    line_start_depth: list[int] = [0] * n_lines
    line_in_block: list[bool] = [False] * n_lines
    brace_close_lines: dict[tuple[int, int], int] = {}
    delim_close_lines: dict[tuple[int, int], int] = {}

    # Delimiter stack entries: (expected_close_char, open_line_1based, depth_before, is_tpl_expr)
    delim_stack: list[tuple[str, int, int, bool]] = []
    in_block_comment = False
    in_template = False

    def _record_close(expected: str, open_ln: int, depth_before: int, close_ln: int) -> None:
        key = (open_ln, depth_before)
        if close_ln > delim_close_lines.get(key, 0):
            delim_close_lines[key] = close_ln
        if expected == "}" and close_ln > brace_close_lines.get(key, 0):
            brace_close_lines[key] = close_ln

    for idx, line in enumerate(lines):
        lineno = idx + 1
        line_start_depth[idx] = len(delim_stack)
        line_in_block[idx] = in_block_comment or in_template
        i = 0
        n = len(line)
        # Track previous significant token on this line for regex-vs-division heuristic.
        prev_kind = "punct"  # "punct", "ident", "keyword", "num", "close"

        while i < n:
            ch = line[i]

            if in_block_comment:
                end = line.find("*/", i)
                if end == -1:
                    break
                in_block_comment = False
                i = end + 2
                continue

            if in_template:
                if ch == "\\":
                    i += 2
                    continue
                if ch == "`":
                    in_template = False
                    prev_kind = "close"
                    i += 1
                    continue
                if ch == "$" and i + 1 < n and line[i + 1] == "{":
                    depth_before = len(delim_stack)
                    delim_stack.append(("}", lineno, depth_before, True))
                    in_template = False
                    prev_kind = "punct"
                    i += 2
                    continue
                i += 1
                continue

            # Whitespace
            if ch in " \t\r":
                i += 1
                continue

            # Comments and regex literals
            if ch == "/":
                nxt = line[i + 1] if i + 1 < n else ""
                if nxt == "/":
                    break  # single-line comment
                if nxt == "*":
                    end = line.find("*/", i + 2)
                    if end == -1:
                        in_block_comment = True
                        break
                    i = end + 2
                    continue
                # Regex literal heuristic: `/` after punct or regex-prefix keyword
                if prev_kind in ("punct", "keyword"):
                    j = i + 1
                    in_class = False
                    found = False
                    while j < n:
                        rc = line[j]
                        if rc == "\\":
                            j += 2
                            continue
                        if rc == "[":
                            in_class = True
                        elif rc == "]":
                            in_class = False
                        elif rc == "/" and not in_class:
                            found = True
                            j += 1
                            while j < n and line[j].isalpha():
                                j += 1
                            break
                        j += 1
                    if found:
                        prev_kind = "close"
                        i = j
                        continue
                prev_kind = "punct"
                i += 1
                continue

            # Quotes
            if ch == "'" or ch == '"':
                quote = ch
                i += 1
                while i < n:
                    sc = line[i]
                    if sc == "\\":
                        i += 2
                        continue
                    if sc == quote:
                        i += 1
                        break
                    i += 1
                prev_kind = "close"
                continue

            if ch == "`":
                in_template = True
                i += 1
                continue

            # Delimiters
            if ch in "{([":
                expected = "}" if ch == "{" else (")" if ch == "(" else "]")
                depth_before = len(delim_stack)
                delim_stack.append((expected, lineno, depth_before, False))
                prev_kind = "punct"
                i += 1
                continue

            if ch in "})]":
                if delim_stack and delim_stack[-1][0] == ch:
                    expected, open_ln, depth_before, is_tpl_expr = delim_stack.pop()
                    _record_close(expected, open_ln, depth_before, lineno)
                    if is_tpl_expr:
                        in_template = True
                        prev_kind = "punct"
                        i += 1
                        continue
                elif delim_stack:
                    # Resync on mismatched close only if expected is on stack
                    for back in range(len(delim_stack) - 1, -1, -1):
                        if delim_stack[back][0] == ch:
                            expected, open_ln, depth_before, is_tpl_expr = delim_stack[back]
                            del delim_stack[back:]
                            _record_close(expected, open_ln, depth_before, lineno)
                            if is_tpl_expr:
                                in_template = True
                            break
                prev_kind = "punct" if ch == "}" else "close"
                i += 1
                continue

            # Identifiers / keywords
            if ch.isalpha() or ch in "_$":
                j = i + 1
                while j < n and (line[j].isalnum() or line[j] in "_$"):
                    j += 1
                word = line[i:j]
                prev_kind = "keyword" if word in _JS_REGEX_PREV_KEYWORDS else "ident"
                i = j
                continue

            # Numbers
            if ch.isdigit():
                j = i + 1
                while j < n and (line[j].isalnum() or line[j] in "._"):
                    j += 1
                prev_kind = "num"
                i = j
                continue

            # Arrow `=>` or other operators/punctuation
            if ch == "=" and i + 1 < n and line[i + 1] == ">":
                prev_kind = "punct"
                i += 2
                continue
            if ch in _JS_REGEX_PREV_CHARS:
                prev_kind = "punct"
            else:
                prev_kind = "close"
            i += 1

    return line_start_depth, brace_close_lines, delim_close_lines, line_in_block


def _strip_trailing_js_comment(line: str) -> str:
    """Strip a trailing ``// ...`` comment without cutting string literals (e.g. ``https://``)."""
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if line[i] == "\\":
                    i += 2
                    continue
                if line[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        if ch == "/" and i + 1 < n and line[i + 1] == "/":
            return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _find_block_end(
    start_ln: int,
    base_depth: int,
    lines: list[str],
    line_start_depth: list[int],
    brace_close_lines: dict[tuple[int, int], int],
    delim_close_lines: dict[tuple[int, int], int],
) -> int:
    """Find the inclusive 1-based end line for a declaration starting at ``start_ln``."""
    # 1. Prefer a `{ ... }` block opened on the declaration line at base_depth.
    if (start_ln, base_depth) in brace_close_lines:
        return brace_close_lines[(start_ln, base_depth)]
    # 2. If another delimiter (`[`, `(`) opened on start_ln and closed on a later line, use it.
    delim_end = delim_close_lines.get((start_ln, base_depth), 0)
    if delim_end > start_ln:
        # Check if a `{` opens on the closing line (e.g. multi-line `function foo(\n a,\n b\n) {`).
        if (delim_end, base_depth) in brace_close_lines:
            return brace_close_lines[(delim_end, base_depth)]
        return delim_end
    # 3. Single-line statement terminated with `;` (e.g. `const X = "https://...";`) ends on start_ln.
    if _strip_trailing_js_comment(lines[start_ln - 1]).endswith(";"):
        return start_ln
    # 4. Otherwise scan forward a short window for a continuation `{` or `;` at base_depth.
    max_look = min(len(lines), start_ln + 15)
    for ln in range(start_ln + 1, max_look + 1):
        if line_start_depth[ln - 1] < base_depth:
            break
        if (ln, base_depth) in brace_close_lines:
            return brace_close_lines[(ln, base_depth)]
        if line_start_depth[ln - 1] == base_depth:
            if _strip_trailing_js_comment(lines[ln - 1]).endswith(";"):
                return ln
    return start_ln


def _clean_banner_title(raw: str) -> str:
    """Strip decorative border chars from a section comment banner."""
    cleaned = raw.strip()
    cleaned = re.sub(r"^[-=─━*\s]+", "", cleaned)
    cleaned = re.sub(r"[-=─━*\s]+$", "", cleaned)
    return _collapse(cleaned)


def _extract_js_entries(
    source: str,
    line_offset: int = 0,
) -> tuple[list[tuple[int, int, str]], list[tuple[int, int, str]]]:
    """Extract ``(sections, symbols)`` from JS ``source``.

    ``line_offset`` is added to every 1-based line number (for inline
    ``<script>`` blocks inside HTML).

    Returns:
    - ``sections``: list of ``(start_line, end_line, title)``
    - ``symbols``:  list of ``(start_line, end_line, formatted_line)``
    """
    lines = source.splitlines()
    if not lines:
        return [], []

    line_start_depth, brace_close_lines, delim_close_lines, line_in_block = _scan_js_structure(lines)

    # Detect outer anonymous IIFE wrapper: `(function () { ... })();`
    top_depth = 0
    outer_iife_line = -1
    for idx, line in enumerate(lines):
        if line_in_block[idx]:
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("/*") or stripped in ('"use strict";', "'use strict';"):
            continue
        if _JS_IIFE_OPEN_RE.match(line):
            ln = idx + 1
            # For `(function () {`, `(` opens at depth 0 and `{` opens at depth 1.
            end_ln = max(delim_close_lines.get((ln, 0), ln), brace_close_lines.get((ln, 1), ln))
            # Treat as outer wrapper when it spans most of the script.
            if end_ln >= len(lines) - 5 and (end_ln - ln) >= 2:
                # Inside `(function () {`, body statements sit at depth 2 if `(` stays open until `})`
                # or depth 1 if `!function () {`. Measure the next non-blank line's depth!
                for probe in range(idx + 1, min(len(lines), idx + 12)):
                    if lines[probe].strip() and not line_in_block[probe]:
                        top_depth = line_start_depth[probe]
                        outer_iife_line = ln
                        break
        break

    raw_sections: list[tuple[int, str]] = []
    symbols: list[tuple[int, int, str]] = []

    # Track active nested container (class or named IIFE) so we can index its direct children.
    # Entry: (kind, end_line_1based, child_depth)
    active_container: tuple[str, int, int] | None = None

    for idx, line in enumerate(lines):
        ln = idx + 1
        if ln == outer_iife_line or line_in_block[idx]:
            continue
        depth = line_start_depth[idx]

        # Retire expired container
        if active_container is not None and ln > active_container[1]:
            active_container = None

        # Check section banners at top_depth (or direct child of a named IIFE)
        is_banner_depth = (
            depth == top_depth
            or (active_container is not None and active_container[0] == "iife" and depth == active_container[2])
        )
        if is_banner_depth:
            bm = _JS_LINE_BANNER_RE.match(line) or _JS_BLOCK_BANNER_RE.match(line)
            if bm:
                title = _clean_banner_title(bm.group(1))
                # Skip closing "--- End ... ---" markers as new section starts
                if title and not title.lower().startswith("end "):
                    raw_sections.append((ln + line_offset, _truncate(title, DOC_LIMIT)))
                continue

        # Direct child of active class or named IIFE
        if active_container is not None and depth == active_container[2]:
            kind, _, cdepth = active_container
            if kind == "class":
                mm = _JS_CLASS_METHOD_RE.match(line)
                if mm:
                    name = mm.group(5)
                    if name not in _JS_CONTROL_KEYWORDS:
                        prefix = "".join(p or "" for p in (mm.group(1), mm.group(2), mm.group(3), mm.group(4)))
                        args = _truncate(_collapse(mm.group(6)), ARGS_LIMIT)
                        end_ln = _find_block_end(ln, depth, lines, line_start_depth, brace_close_lines, delim_close_lines)
                        s_abs, e_abs = ln + line_offset, end_ln + line_offset
                        symbols.append((s_abs, e_abs, f"  {_fmt_range(s_abs, e_abs)}: {prefix}{name}({args})"))
                continue
            elif kind == "iife":
                # Index functions/classes/window hooks inside a named section IIFE (indented 2 spaces)
                fm = _JS_FN_DECL_RE.match(line)
                if fm:
                    is_async = "async " if fm.group(1) else ""
                    star = "*" if fm.group(2) else ""
                    name = fm.group(3)
                    args = _truncate(_collapse(fm.group(4)), ARGS_LIMIT)
                    end_ln = _find_block_end(ln, depth, lines, line_start_depth, brace_close_lines, delim_close_lines)
                    s_abs, e_abs = ln + line_offset, end_ln + line_offset
                    symbols.append((s_abs, e_abs, f"  {_fmt_range(s_abs, e_abs)}: {is_async}function{star} {name}({args})"))
                    continue
                wm = _JS_WINDOW_ASSIGN_RE.match(line)
                if wm:
                    rhs = _truncate(_collapse(wm.group(3)), RHS_LIMIT)
                    end_ln = _find_block_end(ln, depth, lines, line_start_depth, brace_close_lines, delim_close_lines)
                    s_abs, e_abs = ln + line_offset, end_ln + line_offset
                    symbols.append((s_abs, e_abs, f"  {_fmt_range(s_abs, e_abs)}: {wm.group(1)}.{wm.group(2)} = {rhs}"))
                    continue
                continue

        if depth != top_depth:
            continue

        # Named IIFE at top_depth: `(function initHermesUpgrades() { ... })();`
        im = _JS_IIFE_OPEN_RE.match(line)
        if im:
            iife_name = im.group(1) or "<anonymous>"
            end_ln = max(
                delim_close_lines.get((ln, depth), ln),
                brace_close_lines.get((ln, depth + 1), ln),
                _find_block_end(ln, depth, lines, line_start_depth, brace_close_lines, delim_close_lines),
            )
            s_abs, e_abs = ln + line_offset, end_ln + line_offset
            symbols.append((s_abs, e_abs, f"{_fmt_range(s_abs, e_abs)}: iife {iife_name}()"))
            if im.group(1):
                # Measure child depth on the next non-blank line inside the IIFE
                for probe in range(idx + 1, min(end_ln, idx + 8)):
                    if lines[probe].strip() and not line_in_block[probe]:
                        active_container = ("iife", end_ln, line_start_depth[probe])
                        break
            continue

        # Function declaration
        fm = _JS_FN_DECL_RE.match(line)
        if fm:
            is_async = "async " if fm.group(1) else ""
            star = "*" if fm.group(2) else ""
            name = fm.group(3)
            args = _truncate(_collapse(fm.group(4)), ARGS_LIMIT)
            end_ln = _find_block_end(ln, depth, lines, line_start_depth, brace_close_lines, delim_close_lines)
            s_abs, e_abs = ln + line_offset, end_ln + line_offset
            symbols.append((s_abs, e_abs, f"{_fmt_range(s_abs, e_abs)}: {is_async}function{star} {name}({args})"))
            continue

        # Class declaration
        cm = _JS_CLASS_DECL_RE.match(line)
        if cm:
            name = cm.group(1)
            base = cm.group(2)
            end_ln = _find_block_end(ln, depth, lines, line_start_depth, brace_close_lines, delim_close_lines)
            s_abs, e_abs = ln + line_offset, end_ln + line_offset
            label = f"class {name} extends {base}" if base else f"class {name}"
            symbols.append((s_abs, e_abs, f"{_fmt_range(s_abs, e_abs)}: {label}"))
            active_container = ("class", end_ln, depth + 1)
            continue

        # const / let / var declaration
        vm = _JS_VAR_DECL_RE.match(line)
        if vm:
            kw, name, rhs_raw = vm.group(1), vm.group(2), vm.group(3)
            rhs = _truncate(_collapse(rhs_raw), RHS_LIMIT)
            end_ln = _find_block_end(ln, depth, lines, line_start_depth, brace_close_lines, delim_close_lines)
            s_abs, e_abs = ln + line_offset, end_ln + line_offset
            symbols.append((s_abs, e_abs, f"{_fmt_range(s_abs, e_abs)}: {kw} {name} = {rhs}"))
            continue

        # window.Foo / globalThis.Foo hook
        wm = _JS_WINDOW_ASSIGN_RE.match(line)
        if wm:
            rhs = _truncate(_collapse(wm.group(3)), RHS_LIMIT)
            end_ln = _find_block_end(ln, depth, lines, line_start_depth, brace_close_lines, delim_close_lines)
            s_abs, e_abs = ln + line_offset, end_ln + line_offset
            symbols.append((s_abs, e_abs, f"{_fmt_range(s_abs, e_abs)}: {wm.group(1)}.{wm.group(2)} = {rhs}"))
            continue

    # Turn raw section starts into inclusive (start, end, title) ranges.
    script_end_abs = len(lines) + line_offset
    sections: list[tuple[int, int, str]] = []
    for i, (s_ln, title) in enumerate(raw_sections):
        e_ln = (raw_sections[i + 1][0] - 1) if i + 1 < len(raw_sections) else script_end_abs
        sections.append((s_ln, max(s_ln, e_ln), title))

    return sections, symbols


def _apply_filter_and_cap(
    header: str,
    groups: list[tuple[str, list[str]]],
    filter_pattern: str | None = None,
    max_lines: int = 0,
) -> str:
    """Assemble sectioned output, apply optional ``filter_pattern`` and ``max_lines`` cap."""
    rx = None
    if filter_pattern:
        try:
            rx = re.compile(filter_pattern, re.IGNORECASE)
        except re.error:
            rx = re.compile(re.escape(filter_pattern), re.IGNORECASE)

    out_lines: list[str] = [header]
    for heading, entries in groups:
        matched = [e for e in entries if rx.search(e)] if rx else list(entries)
        if not matched:
            continue
        if heading:
            out_lines.append(heading)
        out_lines.extend(matched)

    if max_lines > 0 and len(out_lines) > max_lines:
        total = len(out_lines)
        if max_lines == 1:
            out_lines = out_lines[:1]
        else:
            kept = max_lines - 1
            out_lines = out_lines[:kept] + [
                f"... (truncated: showed {kept} of {total} lines; narrow with --section or --filter)"
            ]

    return "\n".join(out_lines) + "\n"


def extract_js_index(
    source: str,
    display_path: str = "<string>",
    *,
    section: str | None = None,
    filter_pattern: str | None = None,
    max_lines: int = 0,
) -> str:
    """Return the compact structural index for a JavaScript file (LF-terminated)."""
    display = display_path.replace("\\", "/")
    total_lines = len(source.splitlines())
    header = f"# {display} ({total_lines} lines)"
    sections, symbols = _extract_js_entries(source, line_offset=0)

    sec_lines = [f"{_fmt_range(s, e)}: {title}" for s, e, title in sections]
    sym_lines = [text for _, _, text in symbols]

    sec_norm = (section or "").strip().lower()
    if not sec_norm or sec_norm == "all":
        groups = [("[SECTIONS]", sec_lines), ("[JS]", sym_lines)]
    elif sec_norm == "sections":
        groups = [("[SECTIONS]", sec_lines)]
    elif sec_norm in ("js", "symbols"):
        groups = [("[JS]", sym_lines)]
    else:
        matched_secs = [(s, e, t) for s, e, t in sections if sec_norm in t.lower()]
        matched_sec_lines = [f"{_fmt_range(s, e)}: {t}" for s, e, t in matched_secs]
        matched_sym_lines = [
            text
            for s_ln, e_ln, text in symbols
            if any(sec_s <= s_ln <= sec_e for sec_s, sec_e, _ in matched_secs)
        ]
        groups = [("[SECTIONS]", matched_sec_lines), ("[JS]", matched_sym_lines)]

    return _apply_filter_and_cap(header, groups, filter_pattern=filter_pattern, max_lines=max_lines)


# ---------------------------------------------------------------------------
# HTML structural indexer (stdlib only)
# ---------------------------------------------------------------------------


def _is_landmark_element(tag: str, elem_id: str) -> bool:
    """Return True if ``<tag id="elem_id">`` is a high-signal navigation landmark."""
    if tag.lower() in _HTML_LANDMARK_TAGS:
        return True
    if any(elem_id.endswith(suffix) for suffix in _HTML_LANDMARK_ID_SUFFIXES):
        return True
    return False


def extract_html_index(
    source: str,
    display_path: str = "<string>",
    *,
    section: str | None = None,
    filter_pattern: str | None = None,
    max_lines: int = 0,
) -> str:
    """Return the compact structural index for an HTML file (LF-terminated).

    Indexes ``<style>`` and ``<script>`` block line ranges, HTML landmark IDs
    and section comments, plus JS section banners and top-level symbols inside
    inline ``<script>`` blocks with file-absolute line numbers.
    """
    display = display_path.replace("\\", "/")
    total_lines = len(source.splitlines())
    header = f"# {display} ({total_lines} lines)"
    starts = _line_starts(source)

    block_lines: list[str] = []
    block_spans: list[tuple[int, int]] = []
    js_sections: list[tuple[int, int, str]] = []
    js_symbols: list[tuple[int, int, str]] = []

    for m in _HTML_TAG_BLOCK_RE.finditer(source):
        tag = m.group(1).lower()
        attrs = m.group(2) or ""
        body = m.group(3) or ""
        block_spans.append((m.start(), m.end()))

        start_ln = _offset_to_lineno(starts, m.start())
        end_ln = _offset_to_lineno(starts, max(m.start(), m.end() - 1))
        span_lines = end_ln - start_ln + 1

        if tag == "script":
            src_m = _HTML_ATTR_SRC_RE.search(attrs)
            if src_m:
                src_val = src_m.group(1) or src_m.group(2) or src_m.group(3) or ""
                block_lines.append(f'{_fmt_range(start_ln, end_ln)}: <script src="{src_val}">')
                continue
            block_lines.append(f"{_fmt_range(start_ln, end_ln)}: <script> ({span_lines} lines)")
            if body.strip():
                body_start_ln = _offset_to_lineno(starts, m.start(3))
                # If the body begins with a newline right after `<script>`, line 1 of body
                # is on body_start_ln (so offset is body_start_ln - 1).
                secs, syms = _extract_js_entries(body, line_offset=body_start_ln - 1)
                js_sections.extend(secs)
                js_symbols.extend(syms)
        else:
            block_lines.append(f"{_fmt_range(start_ln, end_ln)}: <style> ({span_lines} lines)")

    # Scan non-style/non-script HTML regions for comment section banners and landmark IDs.
    landmark_entries: list[tuple[int, str]] = []
    pos = 0
    html_chunks: list[tuple[int, str]] = []
    for b_start, b_end in block_spans:
        if pos < b_start:
            html_chunks.append((pos, source[pos:b_start]))
        pos = max(pos, b_end)
    if pos < len(source):
        html_chunks.append((pos, source[pos:]))

    for chunk_offset, chunk in html_chunks:
        for cm in _HTML_COMMENT_RE.finditer(chunk):
            raw_c = cm.group(1).strip()
            # Keep banner comments (=== / --- / ***) or concise top-level section markers
            if re.match(r"^[-=─━*]{2,}", raw_c) or "===" in raw_c:
                title = _clean_banner_title(raw_c)
                if title:
                    ln = _offset_to_lineno(starts, chunk_offset + cm.start())
                    landmark_entries.append((ln, f"{ln}: <!-- {_truncate(title, DOC_LIMIT)} -->"))
        for tm in _HTML_OPEN_TAG_RE.finditer(chunk):
            tag = tm.group(1)
            attrs = tm.group(2) or ""
            idm = _HTML_ATTR_ID_RE.search(attrs)
            if not idm:
                continue
            elem_id = idm.group(1) or idm.group(2) or ""
            if _is_landmark_element(tag, elem_id):
                ln = _offset_to_lineno(starts, chunk_offset + tm.start())
                landmark_entries.append((ln, f'{ln}: <{tag.lower()} id="{elem_id}">'))

    landmark_entries.sort(key=lambda item: item[0])
    landmark_lines = [text for _, text in landmark_entries]
    sec_lines = [f"{_fmt_range(s, e)}: {title}" for s, e, title in js_sections]
    sym_lines = [text for _, _, text in js_symbols]

    sec_norm = (section or "").strip().lower()
    if not sec_norm or sec_norm == "all":
        groups = [
            ("[BLOCKS]", block_lines),
            ("[LANDMARKS]", landmark_lines),
            ("[SECTIONS]", sec_lines),
            ("[JS]", sym_lines),
        ]
    elif sec_norm == "blocks":
        groups = [("[BLOCKS]", block_lines)]
    elif sec_norm == "landmarks":
        groups = [("[LANDMARKS]", landmark_lines)]
    elif sec_norm == "sections":
        groups = [("[SECTIONS]", sec_lines)]
    elif sec_norm in ("js", "symbols"):
        groups = [("[JS]", sym_lines)]
    else:
        matched_landmarks = [line for line in landmark_lines if sec_norm in line.lower()]
        matched_secs = [(s, e, t) for s, e, t in js_sections if sec_norm in t.lower()]
        matched_sec_lines = [f"{_fmt_range(s, e)}: {t}" for s, e, t in matched_secs]
        matched_sym_lines = [
            text
            for s_ln, e_ln, text in js_symbols
            if any(sec_s <= s_ln <= sec_e for sec_s, sec_e, _ in matched_secs)
        ]
        groups = [
            ("[LANDMARKS]", matched_landmarks),
            ("[SECTIONS]", matched_sec_lines),
            ("[JS]", matched_sym_lines),
        ]

    return _apply_filter_and_cap(header, groups, filter_pattern=filter_pattern, max_lines=max_lines)


# ---------------------------------------------------------------------------
# Unified entry point & CLI
# ---------------------------------------------------------------------------


def extract_index(
    path: str | Path,
    lang: str = "auto",
    *,
    section: str | None = None,
    filter_pattern: str | None = None,
    max_lines: int = 0,
) -> str:
    """Return the structural index for the file at ``path``.

    ``lang`` is ``"auto"`` (detect from suffix/shebang/doctype), ``"python"``,
    ``"html"``, ``"js"`` (alias ``"javascript"``), or ``"go"``. Raises
    SourceIndexError on any problem; never returns partial output.
    """
    if lang not in _SUPPORTED_LANG_ARGS:
        raise SourceIndexError(
            f"unsupported language: {lang!r} (expected auto, python, html, js, or go)"
        )
    if max_lines < 0:
        raise SourceIndexError(f"--max-lines must be >= 0 (got {max_lines})")

    file_path = Path(path)
    try:
        if not file_path.exists():
            raise SourceIndexError(f"no such file or directory: {file_path}")
        if file_path.is_dir():
            raise SourceIndexError(f"not a file: {file_path}")
        data = file_path.read_bytes()
    except OSError as exc:
        raise SourceIndexError(f"cannot read {file_path}: {exc}") from exc

    head = data[:1024].decode("utf-8", errors="replace")
    norm_lang = "js" if lang == "javascript" else lang
    effective = norm_lang if norm_lang != "auto" else detect_language(file_path, head)
    if effective == "go":
        raise SourceIndexError(
            f"Go indexing is not supported yet; only Python, HTML, and JavaScript are supported ({file_path})"
        )
    if effective not in ("python", "html", "js"):
        raise SourceIndexError(
            f"cannot detect a supported language for {file_path}; "
            "supported languages are Python, HTML, and JavaScript "
            "(pass --lang python|html|js to force)"
        )
    try:
        source = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SourceIndexError(
            f"{file_path} is not valid UTF-8 (binary or other encoding)"
        ) from exc

    display = file_path.as_posix()
    if effective == "python":
        text = extract_python_index(source, display_path=display)
        if not section and not filter_pattern and not max_lines:
            return text
        py_lines = text.splitlines()
        py_header = py_lines[0] if py_lines else f"# {display} (0 lines)"
        body = py_lines[1:]
        if section and section.strip().lower() not in ("all", ""):
            sec_l = section.strip().lower()
            if sec_l == "imports":
                body = [ln for ln in body if ln.startswith(("DOC:", "IMPORTS:"))]
            elif sec_l == "classes":
                body = [ln for ln in body if ": class " in ln or ln.startswith("  ")]
            elif sec_l in ("functions", "defs"):
                body = [ln for ln in body if ": def " in ln or ": async def " in ln]
            else:
                body = [ln for ln in body if sec_l in ln.lower()]
        return _apply_filter_and_cap(py_header, [("", body)], filter_pattern=filter_pattern, max_lines=max_lines)
    if effective == "html":
        return extract_html_index(
            source,
            display_path=display,
            section=section,
            filter_pattern=filter_pattern,
            max_lines=max_lines,
        )
    return extract_js_index(
        source,
        display_path=display,
        section=section,
        filter_pattern=filter_pattern,
        max_lines=max_lines,
    )


def _reconfigure(stream) -> None:
    """Best-effort UTF-8 + LF output so Windows consoles/pipes stay clean."""
    try:
        stream.reconfigure(encoding="utf-8", errors="replace", newline="")
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="source-index.py",
        description="Print a compact structural index (sections & symbol line numbers) of a source file.",
    )
    parser.add_argument("path", help="file to index")
    parser.add_argument(
        "--lang",
        choices=("auto", "python", "html", "js", "javascript", "go"),
        default="auto",
        help="language hint (default: auto; Python, HTML, and JS supported)",
    )
    parser.add_argument(
        "--section",
        default=None,
        help="section filter: blocks|landmarks|sections|js|all, or a named section substring",
    )
    parser.add_argument(
        "--filter",
        dest="filter_pattern",
        default=None,
        help="case-insensitive regex/substring filter over indexed entries",
    )
    parser.add_argument(
        "--max-lines",
        type=int,
        default=0,
        help="cap output to at most N lines (0 = unlimited)",
    )
    args = parser.parse_args(argv)
    _reconfigure(sys.stdout)
    _reconfigure(sys.stderr)
    try:
        text = extract_index(
            args.path,
            args.lang,
            section=args.section,
            filter_pattern=args.filter_pattern,
            max_lines=args.max_lines,
        )
    except SourceIndexError as exc:
        print(f"source-index: error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # the contract is: never leak a traceback
        print(f"source-index: error: unexpected {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
