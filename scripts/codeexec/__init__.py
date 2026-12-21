"""Token-frugal codebase exploration helpers for agents (stdlib only).

Every function returns a single ``str`` that truncates itself to a hard
character cap, so a multi-step exploration (grep -> index -> read call sites)
can run inside ONE Python script that prints only the concise conclusion;
the intermediate dumps never have to enter the model's context.

Functions
---------
``read(path, offset, limit, max_chars)``
    Numbered lines (``"<lineno>: <text>"``) from a file.
``grep(pattern, path, include, limit, max_chars)``
    Regex matches as ``"<rel/path>:<lineno>: <line>"`` lines.
``glob(pattern, path, limit, max_chars)``
    Matching relative paths, one per line.
``index(path, lang, max_chars)``
    Structural index of a Python, HTML, or JS file via ``scripts/source-index.py``.
``run(cmd, timeout, cwd, max_chars)``
    Subprocess output as one combined string.

Guarantees
----------
* ``.git``, ``__pycache__``, ``node_modules``, ``runs`` and the rest of
  ``DEFAULT_SKIP_DIRS`` are never walked: every directory scan prunes them
  in place, and a starting directory that is itself a skip dir yields ``""``.
* Output is hard-capped (``DEFAULT_MAX_CHARS`` / ``DEFAULT_INDEX_MAX_CHARS``);
  a ``...[truncated ...]`` notice reports how much was cut.
* ``index`` fails loudly (``SourceIndexError``) on Go, unsupported, missing or
  syntax-error files -- never a silent empty string.

Typical use (one script, one conclusion)::

    import sys
    sys.path.insert(0, "<wolfepack-path>/scripts")
    from codeexec import grep, index, read

    print(grep("def _spawn", "packages/wolfeden", include="*.py"))
    print(read("packages/wolfeden/server.py", offset=8227, limit=40))
"""
from __future__ import annotations

import fnmatch
import importlib.util
import os
import re
import subprocess
from pathlib import Path

__all__ = [
    "read",
    "grep",
    "glob",
    "index",
    "run",
    "DEFAULT_SKIP_DIRS",
    "DEFAULT_MAX_CHARS",
    "DEFAULT_INDEX_MAX_CHARS",
    "SourceIndexError",
]

# Directories never entered by any recursive walk (grep / glob).
DEFAULT_SKIP_DIRS = frozenset({
    ".git",
    "__pycache__",
    "node_modules",
    "runs",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    "dist",
    "build",
})

DEFAULT_MAX_CHARS = 24_000        # read / grep / glob / run
DEFAULT_INDEX_MAX_CHARS = 40_000  # index (a full server.py index is ~30 KB)

_GREP_MAX_FILE_BYTES = 2_000_000  # files larger than this are not scanned
_GREP_LINE_CHARS = 200            # a matched line is trimmed to this length
_BINARY_SNIFF_BYTES = 4096        # bytes checked for a NUL before text scan


def _load_source_index():
    """Load the hyphenated ``scripts/source-index.py`` sitting next to this package."""
    script_path = Path(__file__).resolve().parent.parent / "source-index.py"
    spec = importlib.util.spec_from_file_location("source_index", script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load the source-index helper: {script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_source_index = _load_source_index()
# Re-exported directly so ``except codeexec.SourceIndexError`` catches exactly
# what source-index.py raises.
SourceIndexError = _source_index.SourceIndexError


def _truncate_output(text: str, max_chars: int, label: str = "output") -> str:
    """Shorten ``text`` to at most ``max_chars`` chars, appending a notice.

    ``max_chars <= 0`` yields ``""``. When the cap is too small for a notice
    (< 80 chars), the text is simply sliced, with ``...`` appended when it
    fits, so the result never exceeds ``max_chars``.
    """
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    total = len(text)
    if max_chars < 80:
        if max_chars <= 3:
            return "..."[:max_chars]
        return text[: max_chars - 3] + "..."
    kept = max_chars - 80
    while True:
        notice = f"\n...[truncated {label}: showed {kept} of {total} chars]"
        if kept + len(notice) <= max_chars:
            return text[:kept] + notice
        if kept <= 0:
            break
        kept -= 1
    if max_chars <= 3:
        return "..."[:max_chars]
    return text[: max_chars - 3] + "..."


def _include_matches(filename: str, rel_posix: str, include: str | None) -> bool:
    """True when a file passes the optional ``include`` fnmatch filter."""
    if include is None:
        return True
    pat = include.replace("\\", "/")
    return fnmatch.fnmatch(filename, pat) or fnmatch.fnmatch(rel_posix, pat)


def read(
    path: str | Path,
    offset: int = 1,
    limit: int = 0,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Return at most ``limit`` numbered lines starting at 1-indexed ``offset``.

    ``offset < 1`` is treated as 1; ``limit <= 0`` reads to end of file. Each
    line is formatted ``"<lineno>: <text>"`` and joined with LF; an offset past
    end of file yields ``""``. The file is read as UTF-8 (BOM tolerated, bad
    bytes replaced) with CRLF/CR normalized to LF. Missing files and
    directories raise (FileNotFoundError / IsADirectoryError / OSError).
    """
    file_path = Path(path)
    if offset < 1:
        offset = 1
    text = file_path.read_text(encoding="utf-8-sig", errors="replace")
    lines = text.splitlines()
    start = offset - 1
    if start >= len(lines):
        return ""
    end = None if limit <= 0 else start + limit
    selected = lines[start:end]
    numbered = "\n".join(f"{offset + i}: {line}" for i, line in enumerate(selected))
    return _truncate_output(numbered, max_chars, label="read")


def grep(
    pattern: str,
    path: str | Path = ".",
    include: str | None = None,
    limit: int = 40,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Return regex matches as ``"<rel/path>:<lineno>: <line>"`` lines.

    ``path`` is a single file or a directory; directories are walked with
    ``DEFAULT_SKIP_DIRS`` pruned, in sorted deterministic order. ``include``
    is an optional fnmatch glob applied to the file name or its relative posix
    path (e.g. ``"*.py"``, ``"packages/wolfeden/*.py"``). Binary files (a NUL
    byte in the first 4 KB) and files over 2 MB are skipped. At most ``limit``
    matches are returned; when the cap is hit and more matches exist, scanning
    stops and a notice is appended. Each matched line is trimmed to 200 chars.
    """
    regex = re.compile(pattern)
    root = Path(path)
    if not root.exists():
        raise FileNotFoundError(f"no such file or directory: {path}")
    matches: list[str] = []
    overflow = False

    def _scan(file_path: Path, rel_posix: str) -> bool:
        """Scan one file; return True when the match cap was exceeded."""
        if not _include_matches(file_path.name, rel_posix, include):
            return False
        try:
            if file_path.stat().st_size > _GREP_MAX_FILE_BYTES:
                return False
            data = file_path.read_bytes()
        except OSError:
            return False
        if len(data) > _GREP_MAX_FILE_BYTES or b"\x00" in data[:_BINARY_SNIFF_BYTES]:
            return False
        text = data.decode("utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if regex.search(line):
                if len(matches) >= limit:
                    return True
                if len(line) > _GREP_LINE_CHARS:
                    line = line[: _GREP_LINE_CHARS - 3].rstrip() + "..."
                matches.append(f"{rel_posix}:{lineno}: {line}")
        return False

    if root.is_file():
        if _scan(root, root.as_posix()):
            overflow = True
    elif root.name not in DEFAULT_SKIP_DIRS:
        for dirpath, dirnames, filenames in os.walk(root):
            if overflow:
                break
            dirnames[:] = [d for d in sorted(dirnames) if d not in DEFAULT_SKIP_DIRS]
            for name in sorted(filenames):
                if overflow:
                    break
                full_path = Path(dirpath) / name
                rel_posix = Path(os.path.relpath(full_path, root)).as_posix()
                if _scan(full_path, rel_posix):
                    overflow = True
                    break
    if overflow:
        matches.append(f"...[truncated grep: limit={limit} matches reached]")
    return _truncate_output("\n".join(matches), max_chars, label="grep")


def _matches_glob(pattern: str, rel_posix: str, name: str) -> bool:
    """Match a glob ``pattern`` against a relative posix path or bare name.

    Patterns without ``/`` match the file name at any depth. A ``**/`` prefix
    matches at any depth including the root (``**/*.py`` matches both
    ``foo.py`` and ``a/b/foo.py``). Otherwise the pattern matches the whole
    relative path (fnmatch semantics: ``*`` may span separators).
    """
    pat = pattern.replace("\\", "/")
    if "/" not in pat:
        return fnmatch.fnmatch(name, pat)
    if pat.startswith("**/"):
        rest = pat[3:]
        return fnmatch.fnmatch(rel_posix, rest) or fnmatch.fnmatch(rel_posix, pat)
    return fnmatch.fnmatch(rel_posix, pat)


def glob(
    pattern: str,
    path: str | Path = ".",
    limit: int = 200,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Return relative paths under ``path`` matching ``pattern``, one per line.

    Directories are walked with ``DEFAULT_SKIP_DIRS`` pruned, in sorted
    deterministic order; a starting directory that is itself a skip dir yields
    ``""``. Matching follows :func:`_matches_glob` semantics. At most ``limit``
    paths are returned; when the cap is hit and more matches exist, walking
    stops and a notice is appended.
    """
    root = Path(path)
    if not root.exists():
        raise FileNotFoundError(f"no such file or directory: {path}")
    if root.is_dir() and root.name in DEFAULT_SKIP_DIRS:
        return ""
    entries: list[str] = []
    overflow = False
    for dirpath, dirnames, filenames in os.walk(root):
        if overflow:
            break
        dirnames[:] = [d for d in sorted(dirnames) if d not in DEFAULT_SKIP_DIRS]
        for name in sorted(filenames):
            if overflow:
                break
            full_path = Path(dirpath) / name
            rel_posix = Path(os.path.relpath(full_path, root)).as_posix()
            if _matches_glob(pattern, rel_posix, name):
                if len(entries) >= limit:
                    overflow = True
                    break
                entries.append(rel_posix)
    if overflow:
        entries.append(f"...[truncated glob: limit={limit} paths reached]")
    return _truncate_output("\n".join(entries), max_chars, label="glob")


def index(
    path: str | Path,
    lang: str = "auto",
    max_chars: int = DEFAULT_INDEX_MAX_CHARS,
    *,
    section: str | None = None,
    filter_pattern: str | None = None,
    max_lines: int = 0,
) -> str:
    """Return the compact structural index of a Python, HTML, or JS file.

    Delegates to ``scripts/source-index.py``'s ``extract_index`` (single
    source of truth), then truncates to ``max_chars``. Fails loudly with
    ``SourceIndexError`` on Go, unsupported, missing or syntax-error files --
    never a silent empty string.
    """
    text = _source_index.extract_index(
        path,
        lang=lang,
        section=section,
        filter_pattern=filter_pattern,
        max_lines=max_lines,
    )
    return _truncate_output(text, max_chars=max_chars, label="index")


def _as_text(chunk) -> str:
    """Normalize a subprocess output chunk (str, bytes or None) to str."""
    if chunk is None:
        return ""
    if isinstance(chunk, bytes):
        return chunk.decode("utf-8", errors="replace")
    return str(chunk)


def run(
    cmd: str | list[str] | tuple[str, ...],
    timeout: float = 30.0,
    cwd: str | Path | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> str:
    """Run a command and return its combined output as one string.

    ``cmd`` is a string (run through the shell) or an argument sequence. The
    result is ``stdout``, then a ``[stderr]`` section when stderr is
    non-empty, then ``[exit_code: N]`` when the exit code is non-zero. A
    timeout returns any partial output plus ``[timeout after Ns]``. The result
    is truncated to ``max_chars``.
    """
    try:
        run_kw: dict = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": timeout,
            "cwd": cwd,
            "shell": isinstance(cmd, str),
        }
        if os.name == "nt":
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(cmd, **run_kw)
    except subprocess.TimeoutExpired as exc:
        parts = []
        stdout_text = _as_text(exc.stdout)
        stderr_text = _as_text(exc.stderr)
        if stdout_text:
            parts.append(stdout_text.rstrip("\n"))
        if stderr_text:
            parts.append("[stderr]\n" + stderr_text.rstrip("\n"))
        parts.append(f"[timeout after {timeout}s]")
        return _truncate_output("\n".join(parts), max_chars, label="run")
    parts = []
    stdout_text = proc.stdout or ""
    stderr_text = proc.stderr or ""
    if stdout_text:
        parts.append(stdout_text.rstrip("\n"))
    if stderr_text:
        parts.append("[stderr]\n" + stderr_text.rstrip("\n"))
    if proc.returncode != 0:
        parts.append(f"[exit_code: {proc.returncode}]")
    return _truncate_output("\n".join(parts), max_chars, label="run")
