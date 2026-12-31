---
name: wolfeden-cards-and-fleet
description: >-
  Emit interactive WolfeDen dispatch-card, action-card/decision-card, and
  theme-safe inline HTML/SVG report cards, query Fleet Capacity / Sara Quotes /
  Basalt GPU spillover guardrails (/api/fleet/*), inspect or trigger Janitor
  runs (/api/janitor/*), and link local files into WolfeDen's fenced file
  preview modal. Use whenever an Alpha or Den Lead presents rich visual
  summaries, proposes cross-project dispatches, asks the Human to pick between
  options or approve something, checks fleet quota/Basalt capacity, or runs
  workspace hygiene.
roles: [den_lead, alpha]
---

# WolfeDen Cards, Fleet Guardrails & Workspace Hygiene (`wolfeden-cards-and-fleet`)

WolfeDen renders interactive cards straight from chat code fences and exposes fleet, janitor, and local-file endpoints. Use this skill when presenting rich visual summaries, proposing cross-project dispatches, checking fleet capacity, or running workspace hygiene.

## 1. Interactive dispatch cards (```dispatch-card```)

Emit a fenced ` ```dispatch-card ` block containing a **single JSON object** when you propose cross-project work or a multi-Bead handoff where the Human/CEO should review live Den capacity (Seats, Betas, Basalt GPU, Pack Quota, Target Alpha status) and decide in one click: **Dispatch Now**, **Queue to Inbox**, or **Dismiss** (the decision persists across reloads).

The exact schema accepted by `parseDispatchCardJson` (in `packages/wolfeden/index.html`):

| Field | Type | Notes |
| --- | --- | --- |
| `target_project` | string, **required** | Target project slug or ID (e.g. `"wolfepack"`) |
| `target_alpha` | string, optional | Lead Alpha handle; leading `@`s normalized to one, defaults to `"@alpha"` |
| `work_size` | string, optional (default `"task"`) | Exactly `"quick_fix"` \| `"task"` \| `"feature"` \| `"epic"` \| `"initiative"` |
| `title` | string, **required unless `payload.subject` is set** | Concise card title |
| `summary` | string, optional | 1-2 sentence scope summary; used as default `payload.body` |
| `bead_count` | integer >= 0, optional | Estimated Beads count |
| `est_pups` | integer >= 0, optional | Estimated Pup runs |
| `recommended_action` | string, optional | `"dispatch"` highlights **Dispatch Now**; `"queue"` highlights **Queue to Inbox** |
| `rationale` | string, optional | Brief reason for the recommendation (capacity/quota/urgency) |
| `payload` | object, optional | Bridge payload sent on click: `subject` defaults to `title`, `body` defaults to `summary \|\| title`; may include `kind`, `priority`, `refs`, `target_pack_id` |

Example:

```json
{
  "target_project": "wolfepack",
  "target_alpha": "@alpha",
  "work_size": "task",
  "title": "Sync the v2 webhook contract with AcmeApp",
  "summary": "Freeze the v2 payload and update both call sites before the 1.4 cut.",
  "bead_count": 3,
  "est_pups": 2,
  "recommended_action": "dispatch",
  "rationale": "AcmeApp is blocked; 2 free Basalt slots and healthy quota.",
  "payload": {
    "kind": "handoff",
    "priority": "high",
    "refs": ["docs/specs/webhook-v2.md", "PR#41"],
    "target_pack_id": "pack_neon"
  }
}
```

- The block must contain exactly one JSON object — an array, trailing prose, or malformed JSON renders an error instead of a card.
- Keep `title` and `summary` tight: they become the bridge message subject/body when the Human clicks.

## 2. Interactive action / decision cards (```action-card``` / ```decision-card```)

**Standing expectation:** emit a decision card **whenever** you present the Human with any decision, approval, cleanup, config choice, policy choice, or multi-option prompt in chat — not only cross-project handoffs (Section 1). The Human clicks an option inside the card; the decision persists across reloads.

A fenced ` ```action-card ` block (alias ` ```decision-card `) containing a **single JSON object** renders as an interactive dark-obsidian/amber decision card: a category badge, context/metric pills, an optional rationale bar, single-select option buttons or multi-select checkboxes, an optional follow-up note, and a Dismiss button. The chosen answer posts back to the thread as a clean `Decision (<title>): …` reply, and any `api_action` on the selected option executes against the strict local allowlist below.

The exact schema accepted by `parseActionCardJson` (in `packages/wolfeden/index.html`):

| Field | Type | Notes |
| --- | --- | --- |
| `id` / `key` | string, optional | Stable identity; when present, the decided state survives re-renders and edits |
| `title` | string, **required** | Concise card title |
| `summary` | string, optional | 1–2 sentence context line under the title |
| `category` | string, optional | `"decision"` (default) \| `"confirm"` \| `"config"` \| `"cleanup"` \| `"policy"` \| `"choice"` — colors the badge |
| `recommended_option_id` | string, optional | Must match one option `id`; that option gets the amber ring + "Recommended" pill |
| `rationale` | string, optional | When present, renders the amber "Recommended" bar above the options |
| `options` | array, **required**, non-empty | Option objects (below) |
| `options[].id` | string, **required** | Unique within the card (duplicates rejected) |
| `options[].label` | string, **required** | Button/checkbox text |
| `options[].description` | string, optional | Secondary line under the label |
| `options[].style` | string, optional | `"primary"` \| `"secondary"` (default) \| `"danger"` \| `"ghost"` |
| `options[].reply_text` | string, optional | Exact reply text posted for this option; defaults to `Decision (<title>): <label>` |
| `options[].api_action` | object, optional | `{ method, path, body? }` — executed against the allowlist below only when the option is selected |
| `context_pills` | array, optional | Chips: strings or `{ label\|key\|k, value\|v }` objects |
| `metrics` | array, optional | Same shapes as `context_pills`, or a plain `{ label: scalar }` object |
| `multi_select` | boolean, optional | `true` renders checkboxes + "Submit Selection"; default is single-select buttons |
| `follow_up_note` | boolean, optional | `true` renders the optional note input; the note is appended to the reply as `Note: …` |
| `follow_up_placeholder` | string, optional | Note input placeholder (default `"Add an optional note…"`) |
| `tier` / `approval_tier` | string \| integer, optional | `"tier3"` \| `"tier_3"` \| `"tier-3"` \| `3` (numeric or `"3"`) marks the card **Tier-3 human-only** (hard lock below) |
| `human_only` / `requires_human_approval` | boolean, optional | `true` marks the card **Tier-3 human-only** — the same hard lock as `tier: "tier3"` |

Example:

```json
{
  "id": "wp-demo-cleanup-window",
  "title": "Prune merged worktrees now?",
  "summary": "Janitor found 5 merged worktrees older than 14 days.",
  "category": "cleanup",
  "context_pills": [{ "label": "Project", "value": "wolfepack" }, { "label": "Worktrees", "value": "5" }],
  "metrics": { "disk_saved_gb": 3.2 },
  "recommended_option_id": "dry_run",
  "rationale": "Dry-run first: it lists exactly what would be removed without touching disk.",
  "options": [
    {
      "id": "dry_run",
      "label": "Run dry-run tick",
      "description": "Reports what would be pruned; writes nothing.",
      "style": "primary",
      "reply_text": "Yes — run the Janitor dry-run now and report the list.",
      "api_action": { "method": "POST", "path": "/api/janitor/run", "body": { "dry_run": true } }
    },
    {
      "id": "skip",
      "label": "Skip for now",
      "style": "ghost",
      "reply_text": "No — leave the merged worktrees alone."
    }
  ],
  "multi_select": false,
  "follow_up_note": true
}
```

**Security — strict local API allowlist.** An `api_action` executes **only** when its `(method, path)` matches one of these rules exactly:

| Method | Path pattern | Label |
| --- | --- | --- |
| `POST` | `/api/janitor/run` | Run Janitor |
| `PATCH` | `/api/janitor/config` | Update Janitor Config |
| `PATCH` | `/api/config` | Update Config |
| `POST` | `/api/beads` | Create Bead |
| `PATCH` | `/api/beads/<id>` | Update Bead |
| `POST` | `/api/beads/<id>/close` | Close Bead |
| `POST` | `/api/projects/<id>/bridge/inbox` | Queue Bridge Memo |
| `POST` | `/api/projects/<id>/bridge/dispatch` | Dispatch Bridge |
| `POST` | `/api/projects/<id>/failover` | Project Failover |
| `POST` | `/api/fleet/apply` | Apply Fleet Policy — requires `confirm: true` (or `dry_run: true`) in `body` |
| `POST` | `/api/fleet/engine-mode` | Switch Local GPU Engine — requires `mode: "quality"\|"performance"` in `body` (rejects `action`/`release_hold`, `restart_active_engine`/`force`, and timeout overrides) |

External URLs (`http://`, `https://`, `//host`, any `scheme:`), paths outside `/api/...`, query strings/fragments/whitespace/control characters, and `..` or percent-encoded traversal (`%2e`, `%2f`, `%5c`, `%00`) are **strictly rejected** — the click shows an inline error, no fetch fires, and the buttons stay enabled. Un-allowlisted `/api/...` paths are rejected the same way, leaving all options enabled so the user can choose another option or dismiss.

- The block must contain exactly one JSON object — malformed JSON, or a missing `title`/`options`, renders an "Invalid decision card" error card instead.
- Decisions persist per card key in localStorage: a decided card shows `Decided: <labels> · <local time>` with its controls disabled; Dismiss shows `Dismissed`. Timestamps render in the viewer's browser-local timezone (Section 3 rule).

**Tier-3 hard lock (`403 tier3_autopick_forbidden`).** A card claiming `tier`/`approval_tier` of `"tier3"`/`"tier_3"`/`"tier-3"`/`3`, or `human_only: true`, or `requires_human_approval: true`, renders the crimson **"Tier-3 · Human Only"** badge pill with an amber left accent and **never shows an auto-pick countdown — even when Auto Decision-Card Mode is globally enabled**. The >=10m auto-decide sweep skips Tier-3 cards, and every automated resolve attempt (`auto_selected: true`, `action_card_auto: true`, or `source: "auto"`) is refused server-side with `403 {"code": "tier3_autopick_forbidden"}`. The card stays open for explicit human CEO approval; a direct human answer always resolves it. Detection is escalation-only (monotone): a Tier-3 claim on an existing card is never un-marked.

## 3. Dark/Light-safe inline report cards (```html``` / ```svg```)

Fenced ` ```html ` or ` ```svg ` blocks render automatically in a strictly sandboxed iframe (`sandbox="allow-scripts"`, no `allow-same-origin`, strict CSP — external scripts/styles are blocked, only `data:`/`blob:` images allowed), with a Preview | HTML toggle, an Expand modal, auto-resize, and live theme switching.

WolfeDen injects CSS custom properties on `:root` (`buildHtmlReportThemeCss`; the iframe's `<html>` carries `data-theme="dark|light"` plus the matching `theme-dark` / `theme-light` class):

| Group | Tokens |
| --- | --- |
| Surfaces | `--bg`, `--surface`, `--surface-2` |
| Borders | `--border`, `--border-strong` |
| Text | `--text`, `--muted`, `--dim` |
| Semantic accents | `--accent` (alias `--claude`), `--ok`, `--warn`, `--danger` |
| Fonts | `--font-sans`, `--font-mono` |

**Default format.** All Alphas and the Den Lead default to dark/light theme-safe ```html``` report cards for
user-facing summaries, updates, structured tables, forecasts, audits, metrics, and status rollups — paired with
a ```dispatch-card``` JSON block (Section 1) whenever the summary proposes cross-project or multi-Bead handoffs.
**Betas and Pups do not need HTML cards** (plain concise markdown is preferred) and should not be interfaced
with directly by humans (operate at the Alpha / Den Lead level).

Rules:

- **Always** style with `var(--...)` tokens — hardcoded hex backgrounds/text look broken in the opposite theme.
- Never load external CDN scripts or stylesheets (blocked by CSP); inline `<style>`/`<script>` inside the card is fine.

**Global timezone rule** (report cards and every WolfeDen surface):

- Never hardcode PT or any fixed timezone in WolfeDen code, UI, report cards, or global defaults.
- Keep backend API timestamps strictly ISO-8601 UTC (`Z`).
- Format every UI timestamp, ETA, and landing time in the viewer's browser local timezone via
  `Intl.DateTimeFormat` with `timeZoneName: 'short'`, e.g.
  `new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short', timeZoneName: 'short' }).format(new Date(isoUtc))`.

### Visual Output Inbox filtering & markers (`wp-e3l.19`)

WolfeDen's **Visual Output Inbox** curates HTML and SVG cards by default so the unread queue stays high-signal:

- **Shown by default (curated):** user-requested deliverables, mockups, design specs, audits, visuals, and action-required cards.
- **Hidden by default:** routine Pulse, Beta, Bridge, and Bead status rollups.
- **Explicit opt-in markers:** add `<!-- inbox:include -->` or `data-inbox="include"` inside the card, or use a fence info tag such as `html inbox`, `html mockup`, `html design`, `html summary`, `html audit`, or `html decision`.
- **Explicit opt-out markers:** add `<!-- inbox:exclude -->` or `data-inbox="exclude"` inside the card, or use a fence info tag such as `html status`, `html no-inbox`, or `html bead`.
- **Escape hatch:** toggle **Show routine status** in the Visual Output Inbox sidebar (or query `GET /api/inbox/outputs?include_all=1` / `/api/inbox/artifacts?include_all=1`) to inspect hidden routine cards. Unread badges and peek strips remain strictly curated even when `include_all=1` is enabled.

### Bead deliverable auto-capture (`wp-ew5.3`)

Curated HTML deliverable cards (`html report`, `html update`, `html spec`,
`html summary`, `html mockup`, `html design`, and `html audit`) belong attached to
their owning Bead so `#beadShowView` provides one-click full-screen preview.

- **Auto-capture:** `beads_attachments.capture_curated_deliverables_from_text()`
  currently captures `html mockup` / `html design` / `html audit` fenced blocks from
  thread output onto the bead's progression story as sha256-deduped `text/html`
  snapshots (kinds mockup/design/report, `source.origin="auto_capture"`; re-scans and
  repeated turns never duplicate).
- **Explicit attach & backfill:** attach `html report`, `html update`, `html spec`,
  `html summary`, and important `.md`/`.html` docs using
  `python <wolfepack-path>/scripts/bead-attach.py` (pointer via `--file`, snapshot via
  `--inline-file`/`--content`, or zero-token backfill via `--scan-refs` with
  `--dry-run` first; see `skills/beads-tasks/SKILL.md`).
- **Excluded:** routine status rollups, plain untagged ` ```html ` status cards, and
  Pulse cards are **never** auto-captured and stay excluded from Bead attachments —
  keeping both the Visual Output Inbox and the Bead story high-signal.

## 4. Fleet capacity, Sara quotes & Basalt guardrails (`/api/fleet/*`)

| Route | Purpose |
| --- | --- |
| `GET /api/fleet/snapshot[?project_id=<id>]` | Live active seats, Betas, Basalt GPU slots (`basalt_slot_cap`), Pack quota, and project backlog summary |
| `GET /api/fleet/pace[?betas=1..12]` | Burn-rate and quota pace projection across Packs |
| `GET /api/fleet/policy` | Current fleet policy: `basalt_pup_cap`, `max_basalt_builders`, `max_basalt_reviewers`, `max_total_active_agents`, `builder_spillover_policy`, `allow_openrouter_spillover`, `spillover_model`, `spillover_chain`, `target_beta_cap`, `max_total_seats`, `max_pups_per_beta`, `tight_headroom_ratio` |
| `POST /api/fleet/simulate` | Pure read-only what-if simulation (zero disk writes) |
| `GET` / `POST /api/fleet/quote` | Stateless read-only cost & capacity quote (below) |
| `GET /api/fleet/audit[?limit=1..200]` | Immutable JSONL audit trail of human-confirmed applies |
| `PATCH /api/fleet/policy` / `POST /api/fleet/apply` | **Tier-3 Human/CEO only** — agents receive `403 human_approval_required` |

**Sara quote (`fleet_quote.v1`).** `GET` or `POST /api/fleet/quote` returns a stateless read-only quote for Den Lead Sara, Alphas, and Humans. Request keys: `work_size`, `bead_count`, `est_pups`, `target_project`, `pack_id`, `priority`, `proposed_policy_patch`, `ttl_seconds` (unknown keys are rejected; deprecated `off_peak_eligible` / `off_peak` / `off_peak_discount_factor` inputs remain type-validated for backwards compatibility and ignored with zero synthetic discount). The response carries `schema_version: "fleet_quote.v1"`, `quote_id`, `quote_hash`, `policy_fingerprint`, `ttl_seconds` (default `900`), `expires_at`, `recommended_action` (`"dispatch"` or `"queue"`), `recommended_action_label`, `queue_strategy`, `days_to_reset`, `rationale`, `projected_eta_hours`, `projected_cost_usd`, `projected_quota_delta_pct`, `worker_split`, `before_vs_after`, `warnings`, `guardrails`, `sara_brief`, `dispatch_card`, and `snapshot_summary`.

**Basalt 2B/2R split (`<= 4` combined cap), 10-agent ceiling & tiered Reviewer routing.**

- `SAFE_BASALT_PUP_CAP = 4` split into **`max_basalt_builders = 2`** + **`max_basalt_reviewers = 2`** (combined hard cap `<= 4`): more than 4 concurrent `local-basalt` Pups share the RTX 5090 Slot 2 KV cache and thrash it, and running 3–4 concurrent Builders degrades Builder Done%. Caps of `5..12` require an explicit `allow_unsafe_basalt_cap: true` acknowledgement and Human/CEO confirmation.
- **10-agent workstation ceiling & queue-first Builders:** `max_total_active_agents = 10` (`2–3` Betas max; Stopped% jumps sharply above 12 active agents) and `builder_spillover_policy = "queue"` — queue excess Builders for `$0 local-basalt` rather than spilling big monolith edits to Flash (`qwen4`/`deepseek`/`glm`). When cloud spillover is used (`allow_openrouter_spillover: true`), the fallback chain is `spillover_model: "qwen4"`, `spillover_chain: ["qwen4", "deepseek", "glm"]`.
- **Tiered Reviewer routing (`--role reviewer --review-tier auto`):** All routine/P1/P2/P3 diffs (regardless of file count or LOC) route to **`$0 local-basalt` (`--effort max`)**, spilling over to **`$0 helium` (native `agy`, `--effort medium`)** when Basalt 2R slots are full (**never** spilling routine reviews to paid `glm-pro`). Paid **`glm-pro` (`OpenRouter/z-ai/glm-5.4`)** is reserved strictly for **`P0` / `security` / `auth` / `oauth` / `billing` / `payment` / `stripe` / `migration` / `secret` / `credential` / `cve` / `rbac` / `tier-3`** at **`--effort medium --max-turns 12`** (~`$0.12`/review based on OpenRouter GLM-5.4 pricing of ~$0.60/1M input and ~$2.20/1M output at medium effort; `--effort max` is clamped to `medium` unless `--force-model`, while explicit `--effort high` is allowed for deep security audits).

**Tier-3 apply.** `POST /api/fleet/apply` requires `confirm: true` and a `quote_hash` matching a fresh `/api/fleet/quote` (`409 stale_quote_hash` if policy drifted since the quote); `dry_run: true` previews without writing. Every confirmed apply lands in the `/api/fleet/audit` trail. As an agent, never attempt apply or a policy patch — quote, recommend, and let the Human decide.

## 5. Janitor workspace hygiene (`/api/janitor/*`)

- `GET /api/janitor/status[?limit=1..100]` — inspect config, the built-in schedule (`15 */6 * * *`), last-run summary, and the audit log.
- `PATCH /api/janitor/config` — update thresholds: `enabled`, `cron`, `dry_run_default`, `min_idle_hours`, `min_closed_bead_days`, `min_surface_age_hours`, `min_artifact_age_hours`, `min_worktree_age_hours`, `max_items_per_tick`, `prune_merged_worktrees`. Refused in demo mode (`403`).
- `POST /api/janitor/run` — trigger a manual tick; defaults to the safe dry-run (`{"dry_run": true}`), supports `{"dry_run": false}` and `overrides`; returns `409` when `already_running`, `403` in demo mode.

Ticks are dry-run by default (`dry_run_default`): nothing changes on disk until a non-dry-run tick runs. Inspect status freely; run a manual tick only when cleanup is actually wanted.

## 6. Local file preview modal (`wp-duh`)

Standard Markdown `file:///` links in chat (e.g. `[report.md](file:///C:/path/to/report.md)`) automatically open WolfeDen's fenced read-only Markdown/file preview modal, fetched via `GET /api/local-file?path=...`. Serving is strictly scoped to allowed workspace roots and blocks `..` traversal plus sensitive files like `.env` and key files. Link reports, specs, and diffs this way instead of pasting their contents into chat.

## 7. Inline Bead references & Bead Preview Deck

WolfeDen automatically highlights Bead IDs (`wp-88t`, `wp-4yc.2`, `bd-123`, `proj-4x2.1` — known prefixes `wp`/`bd`/`bs`/`wd`, plus any `prefix-body` with a 3+ character body containing a digit) in rendered chat Markdown prose and standalone backtick spans (e.g. `` `wp-88t` ``). A highlighted reference is an interactive button:

- **Hover** (or keyboard focus) previews that Bead in the message's Bead Preview Deck without navigating; hover-out restores the pinned Bead immediately.
- **Click** (or `Enter`/`Space`) pins it; the stage's **Open Show Page** button jumps directly to `#bead=<id>` (`#beadShowView`).
- References inside fenced code blocks, multi-token inline code spans, HTML tags, link tokens, `@mentions`, and bare URLs are never highlighted, and common technical tokens (`sha`, `api`, `css`, `v2`, model names...) sit on a stop-prefix list, so ordinary hyphenated English never lights up.

**Bead Preview Deck.** When a message mentions Beads inline, WolfeDen mounts a compact 1-line **collapsed chip bar** by default (**0 eager `/api/beads/*` calls on thread load**) and applies **thread-level latest-only deduplication** — walking assistant/council turns latest-first so duplicate auto-detected chips already surfaced in a newer message are suppressed on older messages (omitting the deck when all its inline refs appear in a newer message). Every inline `[data-bead-ref]` in older messages stays hoverable and clickable to lazily open a preview right beneath that message. Hovering (or focusing) any inline ref or chip lazily expands the preview stage and fetches `GET /api/beads/<id>?view=preview` (with 60s client SWR cache, 30s not-found cache, errors never cached, shimmer while loading, and Retry on failure); clicking pins the stage open; the single-click **Expand / Collapse** button toggles the stage anytime. The Bead Show page's legacy (non-PACK-SITREP) description renders with the same pretty body layout.

**Pretty body layout.** PACK-SITREP descriptions render as numbered section cards (1. MISSION, 2. ACCEPTANCE, 3. FLEET & SCOPE, 4. RISKS & BLOCKERS). Legacy descriptions render lead paragraph -> numbered scope list -> interactive acceptance checkboxes (dual-classed so the existing sitrep progress PATCH handler keeps updating the progress bar unchanged) -> the `Done when` clause. Telemetry pills show the ETA (`~18m`, `1h 20m`, plus a viewer-local landing time while the Bead is open), run/pup counts, compact token totals, cost (`$X.XX` or `$0 local`), and cycle time. Every timestamp follows the **global timezone rule** from Section 3: viewer-local `Intl.DateTimeFormat` with `timeZoneName: 'short'`; never hardcode a fixed timezone.

**`bead-cards` fence.** To present a curated expanded deck for new Beads, state changes, or roadmaps instead of a collapsed inline chip bar, emit a fenced block (never suppressed by thread-level dedupe; includes a single-click Collapse/Expand toggle):

````markdown
```bead-cards
{"title": "Merge order", "selected": "wp-88t", "beads": ["wp-88t", "wp-89x"]}
```
````

It accepts a plain JSON array of Bead ids or an object with `beads`/`items`/`refs` plus optional `selected` and `title`. Entries may be id strings or hint objects (`title`, `status`, `priority`, `assignee`, `summary`, `description`, `labels`, `issue_type`, `updated_at`) so tab titles and stages render without a network round-trip. Invalid JSON renders a visible `Invalid bead-cards block: ...` note; an unclosed fence shows a loading line while the agent is still streaming.
