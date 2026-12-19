#!/usr/bin/env python3
"""Print a compact, deterministic structural index of a source file.

Zero-dependency (stdlib ``ast`` only) indexer for agents: run it before reading
a large Python file so you can Read only the targeted line ranges instead of
the whole file. Also importable for reuse by other scripts (for example
``scripts/codeexec/__init__.py``); because the filename is hyphenated, load it
with ``importlib.util.spec_from_file_location``.

Usage:
    python scripts/source-index.py <path> [--lang auto|python|go]

Output format (stdout, LF, deterministic, diffable):

    # <posix/path> (<total lines> lines)
    DOC: <first non-empty docstring line, <= 120 chars>
    IMPORTS: mod1, mod2, ...          module-level imports, sorted, deduplicated
    <lineno>: NAME = <rhs>            top-level assignment (rhs <= 60 chars)
    <lineno>: NAME: <ann> = <rhs>     annotated assignment (no value: no "= rhs")
    <lineno>: def name(<args>) -> ret function ("async def" when applicable)
    <lineno>: class Name(<bases>)     class
      <lineno>: def method(...)       nested members, 2-space indent per level

Truncation limits: rhs and return annotations 60 chars, signatures 120,
class bases 80, docstring line 120; cut text ends with "...".

Failure contract: every problem raises SourceIndexError; the CLI prints
``source-index: error: <msg>`` to stderr, writes nothing to stdout, and exits
1 -- never a traceback, never silent empty output. Only Python is indexed
today; Go and other languages fail loudly.
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

__all__ = [
    "SourceIndexError",
    "detect_language",
    "extract_python_index",
    "extract_index",
    "main",
]

PYTHON_SUFFIXES = frozenset({".py", ".pyi", ".pyw"})
GO_SUFFIXES = frozenset({".go"})

RHS_LIMIT = 60     # truncated right-hand sides and return annotations
ARGS_LIMIT = 120   # function signature text
BASES_LIMIT = 80   # class base list
DOC_LIMIT = 120    # module docstring first line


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


def detect_language(path: Path, source_head: str = "") -> str:
    """Return ``"python"``, ``"go"`` or ``"unknown"`` for a path.

    The file suffix wins; a Python shebang in ``source_head`` (the first line
    of the file, used only for detection) is the fallback for files without a
    recognised suffix.
    """
    suffix = Path(path).suffix.lower()
    if suffix in PYTHON_SUFFIXES:
        return "python"
    if suffix in GO_SUFFIXES:
        return "go"
    first_line = source_head.split("\n", 1)[0] if source_head else ""
    if first_line.lstrip().startswith("#!") and "python" in first_line.lower():
        return "python"
    return "unknown"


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


def extract_index(path: str | Path, lang: str = "auto") -> str:
    """Return the structural index for the file at ``path``.

    ``lang`` is ``"auto"`` (detect from suffix or shebang), ``"python"`` or
    ``"go"``. Raises SourceIndexError on any problem; never returns partial
    output.
    """
    if lang not in ("auto", "python", "go"):
        raise SourceIndexError(f"unsupported language: {lang!r} (expected auto, python, or go)")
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
    effective = lang if lang != "auto" else detect_language(file_path, head)
    if effective == "go":
        raise SourceIndexError(
            f"Go indexing is not supported yet; only Python is currently supported ({file_path})"
        )
    if effective != "python":
        raise SourceIndexError(
            f"cannot detect a supported language for {file_path}; "
            "only Python is currently supported (pass --lang python if it is Python)"
        )
    try:
        source = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SourceIndexError(
            f"{file_path} is not valid UTF-8 (binary or other encoding); "
            "only Python source is currently supported"
        ) from exc
    return extract_python_index(source, display_path=file_path.as_posix())


def _reconfigure(stream) -> None:
    """Best-effort UTF-8 + LF output so Windows consoles/pipes stay clean."""
    try:
        stream.reconfigure(encoding="utf-8", errors="replace", newline="")
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="source-index.py",
        description="Print a compact structural index (symbol line numbers) of a source file.",
    )
    parser.add_argument("path", help="file to index")
    parser.add_argument(
        "--lang",
        choices=("auto", "python", "go"),
        default="auto",
        help="language hint; only Python is indexed today (default: auto)",
    )
    args = parser.parse_args(argv)
    _reconfigure(sys.stdout)
    _reconfigure(sys.stderr)
    try:
        text = extract_index(args.path, args.lang)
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
