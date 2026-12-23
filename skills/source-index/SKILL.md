---
name: source-index
description: >-
  Print a compact structural index of a Python, HTML, JavaScript, or CSS file
  (blocks, landmarks, section banners, theme/at-rule CSS landmarks, and top-level
  symbols with exact line ranges) using only the Python stdlib. Use before reading
  any large `.py`, `.html`, `.js`, or `.css` file (especially the 70k-line
  `packages/wolfeden/index.html` or `server.py`) so you can Read targeted line
  ranges instead of the whole file.
---

# Source Index (`source-index`)

`scripts/source-index.py` builds a compact, deterministic structural outline with exact line numbers and line ranges using only the Python stdlib (`ast` for Python; a zero-dependency lexer/scanner for `.html`, `.js`, and `.css`). **Before reading any `.py`, `.html`, `.js`, or `.css` file over ~400 lines** (e.g. `packages/wolfeden/index.html`, ~71k lines, or `packages/wolfeden/server.py`, ~36k lines), run the indexer first, then `Read` only the line ranges you need — typically a 5-20x token saving on large monoliths.

## Usage

```bash
python <wolfepack-path>/scripts/source-index.py <path>
python <wolfepack-path>/scripts/source-index.py <path> --lang auto|python|html|js|css
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section blocks
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section landmarks
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section css --max-lines 60
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section theme
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section at-rules
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section fleet --max-lines 80
python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --filter "renderHeader|fetchSchedules"
python <wolfepack-path>/scripts/source-index.py site/static/styles.css --section css
```

- `--lang auto` (default): detect from suffix (`.py`/`.pyi`/`.pyw`, `.html`/`.htm`, `.js`/`.mjs`/`.cjs`, `.css`), shebang (`python`, `node`/`deno`/`bun`), or HTML doctype/root tag. **Go is not indexed yet** and fails loudly.
- `--section NAME`:
  - Built-in views for HTML: `blocks` (`<style>`/`<script>` ranges), `landmarks` (HTML landmark `id`s & `<!-- === ... -->` banners), `sections` (JS section comment ranges), `css` (all inline-`<style>` CSS groups: banners, theme, at-rules, selectors), `theme`, `at-rules`, `js` (top-level JS symbols), or `all`.
  - Built-in views for CSS: `sections` (banner ranges), `theme` (`:root` / `[data-theme=...]` / `[data-layout=...]` token blocks), `at-rules` (also `media`, `keyframes`), `css` (major selector groups), or `all`.
  - Built-in views for JS: `sections`, `js` (or `symbols`), or `all`.
  - Built-in views for Python: `imports`, `classes`, `functions`, or `all`.
  - **Named section jump:** pass any substring (e.g. `--section fleet`, `--section "Bead Show"`, `--section recall`) to jump directly to matching landmarks, section banners, and only the JS symbols and CSS landmarks inside those section ranges.
- `--filter PATTERN`: case-insensitive regex or substring filter across indexed entries (preserving the `# <path>` header and non-empty section headings).
- `--max-lines N`: cap total output lines (`0` = unlimited) with a truncation notice so large HTML/JS/CSS indexes never bloat context.
- Zero dependencies (stdlib only); output is deterministic, LF-terminated, and diffable.

## Cross-project use (any project fence)

The canonical invocation above works from EVERY project — WolfePack, Halo,
BeatStash or any other worktree — not just this repo:

- **Gate 0 allow-lists the installed repo's own `<wolfepack-path>/scripts/source-index.py`**
  (that exact resolved path, rendered here at sync time) as a read-only helper
  callable from any project fence (`packages/wolfeden/permissions.py`:
  `_is_safe_source_index_call`). A bare relative `scripts/source-index.py` only
  exists inside this repo — never use it outside the wolfepack checkout.
- The indexer is read-only, but **the target argument must still resolve inside
  the CALLER's active project/worktree fence**: index your own project's files,
  never another project's. Out-of-fence targets, protected secrets (`.env`,
  credential files) and any look-alike `source-index.py` path always fail closed.
- Every provider target (Claude, Antigravity, Codex) also gets a **provisioning
  copy bundled next to this SKILL.md** by `scripts/sync-skills.py`
  (`<skill-dir>/source-index.py`, regenerated on every sync). Under the default
  autonomous-in-fence Gate 0 mode the read-only shared-skills exemption covers
  that copy too; the canonical repo path remains the primary invocation.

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

### HTML (`.html`), JavaScript (`.js`), and inline CSS

```text
# packages/wolfeden/index.html (71100 lines)
[BLOCKS]
11-13384: <style> (13374 lines)
16199: <script src="/js/recall-modal.js">
[LANDMARKS]
13764: <section id="projectsView">
[SECTIONS]
43741-45319: Fleet Capacity Phase 2 UI helpers (wp-4yc.3)
[CSS-SECTIONS]
8106-8968: Chat stream overflow & wrapping hardening (all viewports)
[THEME]
113-175: :root
180-239: :root[data-theme="light"], body.theme-light, body.light
[AT-RULES]
2453-2459: @media (max-width: 760px)
2738-2742: @keyframes pulse
[JS]
43779-43835: async function fleetFetchJson(fetchImpl, url, init, opts)
```

- Inline `<script>` outer IIFEs (`(function () { ... })()`) are unwrapped automatically so top-level `function`, `async function`, `class` (plus methods indented 2 spaces), `const`/`let`/`var`, `window.*` hooks, and named section IIFEs all show exact file-absolute `start-end` line ranges.
- Inline `<style>` blocks are scanned with **file-absolute** line numbers (never relative to the `<style>` tag), so a range from the index maps straight onto a `Read` `offset`/`limit`.

### CSS (`.css`, or every inline `<style>` block in HTML)

```text
# site/static/styles.css (illustrative excerpt)
[SECTIONS]
1-17: Design Tokens
18-45: Buttons
[THEME]
2-5: :root
7-10: :root[data-theme="light"], body.theme-light
12-14: [data-layout="compact"]
[AT-RULES]
25-27: @media (max-width: 640px)
29-31: @container sidebar (min-width: 200px)
33-35: @supports (display: grid)
37-39: @layer utilities
41-44: @keyframes pulse
[CSS]
19-21: .btn (3 rules)
23: .card
```

- `[SECTIONS]` are the `/* === Title === */` and `/* --- Title --- */` banner ranges.
- `[THEME]` holds `:root` and `[data-theme=...]` / `[data-layout=...]` token blocks (e.g. light-theme parity overrides).
- `[AT-RULES]` holds `@media`, `@container`, `@supports`, `@layer`, and `@keyframes` blocks with their exact ranges.
- `[CSS]` groups consecutive top-level rules that share their first compound into one line (`.btn`, `.btn.active`, `.btn:hover` -> `19-21: .btn (3 rules)`), and lists a single rule on its own line. Simple root wrappers (`body .btn`, `html .btn`, `* .btn`) are looked through so they group with `.btn`, while `:root` / `[data-theme=...]` / `[data-layout=...]` rules appear directly in `[THEME]`.
- The scanner is comment- and string-aware, so a `{` inside a CSS comment or `content: "{"` never unbalances a range.

## Workflow (especially for `packages/wolfeden/index.html`)

1. Orient in one call:
   - `python <wolfepack-path>/scripts/source-index.py packages/wolfeden/index.html --section sections --max-lines 80`
   - or jump straight to a feature: `--section <feature> --max-lines 80`
   - or find a symbol: `--filter "<symbol>"`
   - or work on styling: `--section css --max-lines 60` then `--section theme` / `--section at-rules` to narrow.
2. Pick the exact `start-end` line range from the index.
3. `Read` ONLY that ~80-line slice with `offset`/`limit` instead of scanning tens of thousands of lines.

## Failure behavior (loud, never silent)

Unsupported files (`.go`, `.md`, `.json`, ...) plus missing, directory, binary, or Python syntax-error files print `source-index: error: <reason>` to stderr, write nothing to stdout, and exit 1 — no traceback. For unsupported files, fall back to `grep`/`glob` searches or targeted `Read`s.

## Reuse from other scripts

The script is also importable (its hyphenated name means loading it needs `importlib.util.spec_from_file_location`): `SourceIndexError`, `detect_language`, `extract_python_index`, `extract_js_index`, `extract_html_index`, `extract_css_index`, `extract_index`, `main`.
