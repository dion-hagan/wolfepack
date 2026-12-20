# WolfeDen Monolith Decomposition Roadmap

Incremental, zero-CDN, backwards-compatible decomposition plan for the two largest files in WolfeDen:

- `packages/wolfeden/index.html` (~45,800 lines: ~13.3k CSS, ~2.8k HTML, ~29.6k JS)
- `packages/wolfeden/server.py` (~25,200 lines: HTTP routing, session/harness indexing, domain handlers)

## Phase 1 (Shipped — `wp-0my.1`)

1. **HTML & JS Structural Indexing (`scripts/source-index.py` + `skills/source-index/SKILL.md`):**
   - Added stdlib-only `.html` and `.js` indexing (`[BLOCKS]`, `[LANDMARKS]`, `[SECTIONS]`, `[JS]` with outer-IIFE unwrapping and exact `start-end` line ranges) plus `--section`, `--filter`, and `--max-lines`.
   - Cuts agent exploration of 45k-line `index.html` to a single ~350ms index lookup + targeted 80-line read.
2. **Frontend Static Module Serving & First 2 UI Modules (`packages/wolfeden/js/`):**
   - Added path-fenced `GET /js/<name>.js` (`application/javascript; charset=utf-8`, `Cache-Control: no-cache`, zero CDN).
   - Extracted `packages/wolfeden/js/recall-modal.js` (`window.WolfeDenRecall`, preserving `window._openRecallModal`).
   - Extracted `packages/wolfeden/js/memory-skills.js` (`window.WolfeDenMemorySkills`, preserving `window._fetchMemoryAndSkills`).
3. **Backend Static Pages & Assets Router (`packages/wolfeden/routes_static.py`):**
   - Extracted `/`, `/index.html`, `/guide`, `/guide.html`, `/about`, `/about.html`, `/assets/*`, `/js/*`, `/favicon.ico`, `/manifest.json`, and `/sw.js` out of `server.py` while keeping `srv.*` lookups dynamic so all test monkeypatches stay intact.

---

## Next Incremental Slices — `packages/wolfeden/index.html`

> **Test-harness prerequisite before extracting inline-tested helper slices:**
> ~30 existing Python/Node unit tests currently extract inline `<script>` blocks from `index.html` via regex. Before moving any pure helper that those suites call directly, introduce a tiny shared test helper (`tests/_js_harness.py`) that concatenates local `<script src="/js/...">` files + inline `<script>` bodies in document order, and migrate each suite as its module is extracted.

| Priority | Target Module (`packages/wolfeden/js/`) | Source Scope in `index.html` | Coupling / Notes |
| --- | --- | --- | --- |
| 1 | `js/schedules-janitor.js` | Cron Schedules + Safe Janitor UI (`initHermesUpgrades` parts 2 & 2b) | Low coupling; keep `window._fetchSchedules`, `window._fetchJanitorStatus`, and staggered boot call intact. |
| 2 | `js/checkpoints-undo.js` | Turn Checkpoints & `/undo` Rollback modal (`initHermesUpgrades` part 4) | Low coupling; depends only on `esc` + active session id. |
| 3 | `js/fleet-capacity.js` | Fleet Capacity Phase 2/3 helpers & What-If drawer (`wp-4yc.3` / `wp-4yc.4`) | Self-contained (~2,050 lines); migrate `test_fleet_capacity_ui.py` & `test_fleet_sara_quote_apply.py` to `_js_harness.py`. |
| 4 | `js/beads-cockpit.js` + `js/bead-show.js` | Bead Sort/ETA engine (`wp-ff2`) + PACK-SITREP Show Page (`wp-p47`) | Self-contained (~1,500 lines); migrate `test_bead_eta_engine.py`, `test_bead_show_page.py`, `test_unified_beads_cockpit_ui.py`. |
| 5 | `js/right-side-panel.js` | Artifacts viewer, in-thread search & drag-resize controller (`wp-uu3`) | ~1,700 lines; migrate `test_right_side_panel.py`. |
| 6 | `js/chat-cards.js` | Inline HTML Report Cards (`wp-z20`), Dispatch Cards (`wp-p64`), Action/Decision Cards (`wp-muq`) | Coordinate after `wp-88t` lands; migrate card Node suites. |
| 7 | `css/wolfeden-base.css` + `css/wolfeden-views.css` | `<style>` block (~13,370 lines) via `/css/<name>.css` | Serve with strict path-fencing alongside `/js/`; keep light-theme parity (`:root[data-theme="light"]`, `body.theme-light`, `body.light`) verified by Playwright dark+light smoke. |

---

## Next Incremental Slices — `packages/wolfeden/server.py`

Every extracted router follows the `routes_static.py` pattern: accept `(handler, path, parts, query, srv)` (or `(handler, path, parts, body, srv)` for POST/PATCH/DELETE), return `True` when handled, and read module-level globals/caches via `srv` so existing `unittest` monkeypatches never break.

| Priority | Target Module (`packages/wolfeden/`) | Scope | Notes |
| --- | --- | --- | --- |
| 1 | `routes_janitor.py` | `/api/janitor/status`, `/api/janitor/config`, `/api/janitor/run` | Tiny (~120 lines), wraps `_janitor`. |
| 2 | `routes_fleet.py` | `/api/fleet/snapshot`, `/pace`, `/policy`, `/quote`, `/audit`, `/simulate`, `/apply` | Cohesive (~350 lines), wraps `_fleet_planner` + caller Tier-3 checks. |
| 3 | `routes_recall_memory.py` | `/api/recall/*`, `/api/memory/*`, `/api/skills/*`, `/api/checkpoints/*` | Mirrors extracted Hermes frontend modules cleanly. |
| 4 | `routes_beads.py` | `/api/beads/*`, `/api/cockpit/health` | Wraps `_beads_store` + `_resolve_beads_context`. |
| 5 | `routes_projects.py` | `/api/projects/*`, `/api/projects/*/bridge/*`, `/api/den-lead/*` | Wraps `_projects`, `_bridge`, and Den Lead sovereignty gates. |
| 6 | `harness_store.py` | Harness session scanning, `.wolfeden-usage-index.json`, tail parsing, usage enrichment | Largest pure-logic block in `server.py` (~3,000 lines); keep cache dicts aliased on `server` for `tests/_isolation.py`. |

---

## Per-Slice Safety Checklist

Every future decomposition PR must verify:

1. **Zero CDN & strict path fencing** (no `https?://` asset/script tags; reject `..`, `%2e`, slashes/backslashes, symlinks escaping root).
2. **`node --check`** passes on every inline `<script>` block AND every file under `packages/wolfeden/js/`.
3. **Playwright E2E Smoke (`tests/test_wolfeden_e2e_smoke.py`)** passes in both Dark and Light themes with zero page/console errors and zero HTTP >= 400 responses.
4. **Monkeypatch parity** — tests patching `server.*` or calling `window._*` hooks stay green without brittle rewrites.
