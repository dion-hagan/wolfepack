---
name: source-index
description: >-
  Print a compact structural index of a Python, HTML, or JavaScript file
  (blocks, landmarks, section banners, and top-level symbols with exact line
  ranges) using only the Python stdlib. Use before reading any large `.py`,
  `.html`, or `.js` file (especially 45k-line `packages/wolfeden/index.html`
  or `server.py`) so you can Read targeted line ranges instead of the whole
  file.
---

# Source Index (`source-index`)

`scripts/source-index.py` builds a compact, deterministic structural outline with exact line numbers and line ranges using only the Python stdlib (`ast` for Python; a zero-dependency lexer/scanner for `.html` and `.js`). **Before reading any `.py`, `.html`, or `.js` file over ~400 lines** (e.g. `packages/wolfeden/index.html`, ~45,800 lines, or `packages/wolfeden/server.py`, ~25,200 lines), run the indexer first, then `Read` only the line ranges you need — typically a 5-20x token saving on large monoliths.

## Usage

```bash
python <wolfepack-path>/scripts/source-index.py <path>
python <wolfepack-path>/scripts/source-index.py <path> --lang auto|python|html|js
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section blocks
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section landmarks
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section sections --max-lines 80
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section fleet --max-lines 80
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --filter "renderHeader|fetchSchedules"
```

- `--lang auto` (default): detect from suffix (`.py`/`.pyi`/`.pyw`, `.html`/`.htm`, `.js`/`.mjs`/`.cjs`), shebang (`python`, `node`/`deno`/`bun`), or HTML doctype/root tag. **Go is not indexed yet** and fails loudly.
- `--section NAME`:
  - Built-in views for HTML: `blocks` (`<style>`/`<script>` ranges), `landmarks` (HTML landmark `id`s & `<!-- === ... -->` banners), `sections` (JS section comment ranges), `js` (top-level JS symbols), or `all`.
  - Built-in views for JS: `sections`, `js` (or `symbols`), or `all`.
  - Built-in views for Python: `imports`, `classes`, `functions`, or `all`.
  - **Named section jump:** pass any substring (e.g. `--section fleet`, `--section "Bead Show"`, `--section recall`) to jump directly to matching landmarks, section banners, and only the JS symbols inside those section ranges.
- `--filter PATTERN`: case-insensitive regex or substring filter across indexed entries (preserving the `# <path>` header and non-empty section headings).
- `--max-lines N`: cap total output lines (`0` = unlimited) with a truncation notice so large HTML/JS indexes never bloat context.
- Zero dependencies (stdlib only); output is deterministic, LF-terminated, and diffable.

## Reading the output

### Python (`.py`)

```text
# packages/wolfeden/server.py (25199 lines)
DOC: First non-empty line of the module docstring (<= 120 chars).
IMPORTS: argparse, ast, json, pathlib, sys
42: MAX_RETRIES = 3
57: DEFAULT_TIMEOUT: float = 30.0
120: def handle_request(req, ctx=None) -> Response
180: class Server
  182: def start(self, host="localhost") -> None
  190: async def _run(self)
```

### HTML (`.html`) and JavaScript (`.js`)

```text
# packages/wolfeden/index.html (45831 lines)
[BLOCKS]
11-13384: <style> (13374 lines)
16199: <script src="/js/recall-modal.js">
16201-45829: <script> (29629 lines)
[LANDMARKS]
13764: <section id="projectsView">
16038: <div id="fleetWhatIfDrawer">
[SECTIONS]
43741-45319: Fleet Capacity Phase 2 UI helpers (wp-4yc.3)
[JS]
43779-43835: async function fleetFetchJson(fetchImpl, url, init, opts)
```

- Inline `<script>` outer IIFEs (`(function () { ... })()`) are unwrapped automatically so top-level `function`, `async function`, `class` (plus methods indented 2 spaces), `const`/`let`/`var`, `window.*` hooks, and named section IIFEs all show exact file-absolute `start-end` line ranges.

## Workflow (especially for `packages/wolfeden/index.html`)

1. Orient in one call:
   - `python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section sections --max-lines 80`
   - or jump straight to a feature: `python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section <feature> --max-lines 80`
   - or find a symbol: `python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --filter "<symbol>"`
2. Pick the exact `start-end` line range from the index.
3. `Read` ONLY that ~80-line slice with `offset`/`limit` instead of scanning tens of thousands of lines.

## Failure behavior (loud, never silent)

Unsupported files (`.go`, `.md`, `.json`, ...) plus missing, directory, binary, or Python syntax-error files print `source-index: error: <reason>` to stderr, write nothing to stdout, and exit 1 — no traceback. For unsupported files, fall back to `grep`/`glob` searches or targeted `Read`s.

## Reuse from other scripts

The script is also importable (its hyphenated name means loading it needs `importlib.util.spec_from_file_location`): `SourceIndexError`, `detect_language`, `extract_python_index`, `extract_js_index`, `extract_html_index`, `extract_index`, `main`.
