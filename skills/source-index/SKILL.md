---
name: source-index
description: >-
  Print a compact structural index of a Python file (every top-level symbol
  with its exact line number) using only the Python stdlib. Use before
  reading any Python file over ~400 lines so you can Read targeted line
  ranges instead of the whole file, and whenever you need to locate a
  function, class, or constant without opening the file.
---

# Source Index (`source-index`)

`scripts/source-index.py` parses a Python file with the stdlib `ast` module and prints a one-line-per-symbol outline with exact line numbers. **Before reading any Python file over ~400 lines** (e.g. `packages/wolfeden/server.py`, ~16,700 lines), run the indexer first, then `Read` only the line ranges you need — typically a 5-10x token saving on large modules.

## Usage

```bash
python <wolfepack-path>/scripts/source-index.py <path>
python <wolfepack-path>/scripts/source-index.py <path> --lang python
```

- `--lang auto` (default): detect from suffix (`.py`, `.pyi`, `.pyw`) or a Python shebang.
- `--lang python` / `--lang go`: force a language. **Go is not indexed yet** and fails loudly.
- Zero dependencies (stdlib only); output is deterministic, LF-terminated, and diffable.

## Reading the output

```text
# packages/wolfeden/server.py (16690 lines)
DOC: First non-empty line of the module docstring (<= 120 chars).
IMPORTS: argparse, ast, json, pathlib, sys
42: MAX_RETRIES = 3
57: DEFAULT_TIMEOUT: float = 30.0
120: def handle_request(req, ctx=None) -> Response
180: class Server
  182: def start(self, host="localhost") -> None
  190: async def _run(self)
```

- `DOC:` module docstring summary; `IMPORTS:` sorted, deduplicated module-level imports.
- `lineno: NAME = value` top-level assignment (value truncated to 60 chars, `...` if cut); annotated forms `NAME: ann` and `NAME: ann = value` appear too.
- `lineno: def name(args) -> ret` functions (`async def` when applicable); args <= 120 chars, return <= 60.
- `lineno: class Name(bases)` classes; nested methods/classes are indented 2 spaces per nesting level.
- Skipped by design: imports inside functions, `if __name__` blocks, local variables.

## Workflow

1. Index the file: `python <wolfepack-path>/scripts/source-index.py path/to/module.py`
2. Pick the line numbers of the symbols you need from the index.
3. `Read` only those ranges with `offset`/`limit` — e.g. lines 180-260 of the example above instead of all 16,690 lines.

## Failure behavior (loud, never silent)

Non-Python files (`.go`, `.js`, `.md`, `.json`, ...) plus missing, binary, or syntax-error files print `source-index: error: <reason>` to stderr, write nothing to stdout, and exit 1 — no traceback. For those files, fall back to `grep`/`glob` searches or targeted `Read`s.

## Reuse from other scripts

The script is also importable (its hyphenated name means loading it needs `importlib.util.spec_from_file_location`): `SourceIndexError`, `detect_language`, `extract_python_index`, `extract_index`, `main`.
