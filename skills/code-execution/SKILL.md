---
name: code-execution
description: >-
  Batch multi-step codebase exploration (grep, index, read call sites,
  synthesize) into ONE Python script built on the zero-dependency
  scripts/codeexec helpers, so only the concise conclusion enters context and
  every intermediate dump is self-truncated. Use whenever a question needs
  more than ~2 lookups.
---

# Code Execution (`codeexec`)

When a question needs **more than ~2 lookups** — grep a pattern, index a big
file, read a few call sites, then synthesize — do it in **one Python script**
that runs every lookup in-process via `scripts/codeexec` and prints **only the
concise conclusion**. Intermediate dumps never enter context: every helper
returns a self-truncating string with a hard cap and a truncation notice.

## Setup

```python
import sys
sys.path.insert(0, "<wolfepack-path>/scripts")
from codeexec import read, grep, glob, index, run
```

## The functions (all return `str`, all self-truncate)

- `read(path, offset=1, limit=0, max_chars=24_000)` — lines from 1-indexed
  `offset` as `"<lineno>: <text>"`; `limit <= 0` reads to end of file. Run
  `index()` first to find the right offset instead of reading whole files.
- `grep(pattern, path=".", include=None, limit=40, max_chars=24_000)` — regex
  matches as `"<rel/path>:<lineno>: <line>"` (each line trimmed to 200
  chars). `path` is a file or directory; `include` is an fnmatch glob on file
  name or relative path (`"*.py"`, `"packages/wolfeden/*.py"`). Binary and
  >2 MB files are skipped.
- `glob(pattern, path=".", limit=200, max_chars=24_000)` — matching relative
  paths, one per line. `"**/*.py"` matches at any depth including the root;
  bare patterns like `"*.py"` match the file name at any depth.
- `index(path, lang="auto", max_chars=40_000)` — compact structural index of
  a Python file (symbol → line number) via `scripts/source-index.py`. Fails
  loudly (`SourceIndexError`) on Go, non-Python, missing or syntax-error
  files; only Python is indexed today.
- `run(cmd, timeout=30.0, cwd=None, max_chars=24_000)` — subprocess output as
  one string: stdout, a `[stderr]` section, `[exit_code: N]` on failure,
  `[timeout after Ns]` on timeout. `cmd` is a string (shell) or argument list.

## Built-in guarantees

- **Noise is never walked:** `.git`, `__pycache__`, `node_modules`, `runs/`
  (plus `.venv`, `dist`, `build`, caches) are pruned from every directory
  scan; passing one as the start path returns `""`.
- **Hard caps:** 24,000 chars for `read`/`grep`/`glob`/`run`, 40,000 for
  `index`. A `\n...[truncated ...]` notice reports what was cut. Tune per
  call with `max_chars=`.

## Windows practice

Write the script to a temp file and run `python <script.py>` — never pipe
Python via stdin (`python -` opens a REPL and hangs waiting for input).

## Example: one script, one conclusion

```python
import sys
sys.path.insert(0, "<wolfepack-path>/scripts")
from codeexec import grep, read

defs = grep(r"^def _spawn_detached", "packages/wolfeden", include="*.py")
calls = grep(r"_spawn_detached\(", "packages/wolfeden", include="*.py")
print("defs:\n" + defs)
print("calls:\n" + calls)
# then print only the synthesis, e.g. where it is defined and called from
```

