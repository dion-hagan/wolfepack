---
name: project-bridge
description: >-
  Cross-project Alpha-to-Alpha communication for WolfeDen Project Packs. Use in a
  Project Lead Alpha session whenever work needs another project: dropping an async
  Inbox memo, sending an urgent Direct Async Dispatch that wakes the target project's
  default Alpha Seat, addressing one registered domain-Alpha seat directly
  (#project/@handle or target_alpha_handle), looking up a project via the directory,
  proposing a Model Stack switch, or answering Tier-2 delegated Pup permission approvals.
roles: [den_lead, alpha]
---

# Alpha-to-Alpha Project Bridge (`project-bridge`)

WolfeDen runs projects as **isolated Packs** — each Pack bundles one Lead Alpha Seat, project-local Betas & Pups, its own memory, Model Stack, and filesystem/API fence. A project runs **one or more Packs**: a primary Pack (`primary_pack_id`) plus any additional Packs. A Pack may additionally register **domain-Alpha seats** (`domain_alphas`): extra Alphas with their own `@handle`, domain and label affinity that share the Pack's fence, memory and stack. This skill is how a **Project Lead Alpha** talks to another project — or to one specific Pack or domain-Alpha seat inside it — without any pack leaking context.

## Who may use this skill (read this first)

- **Project Lead Alphas, the Level 4 Den Lead (`WOLFEDEN_SCOPE=den`), and the Human/CEO only.** Every endpoint below is `alpha_only`-gated server-side (`den_lead` has full cross-project bridge access).
- **Betas and Pups are fenced to their own project.** They get `403 alpha_only` on `/api/projects/directory` and `403` on every `bridge/*` endpoint (`"Cross-project communication requires your Project Alpha"`). A Beta that needs something from another project **escalates to its own Project Lead Alpha** — never attempts the bridge itself.
- A same-project Beta may not even run Council consults unless `bridge_policy.allow_beta_council_consults: true` is set for that project.
- Project Alphas operate within `$WOLFEDEN_PROJECT_ID` using `$WOLFEDEN_THREAD_TOKEN` and never bridge on behalf of another project. The Den Lead operates at `WOLFEDEN_SCOPE=den` (stamped `from_project_id: "den"`).

## Addressing: `@handle` is NOT the bridge

Getting this wrong is the most common mistake — they are two different mechanisms:

| You type | What happens | Scope |
| --- | --- | --- |
| `@wolfe`, `@sara` (Council consult) | Stateless **read-only second opinion** running in **your current project's `cwd`** and context | **Same project only.** Never crosses projects, never interrupts another project's live Alpha seat |
| `#wolfepack`, `#acme-app` (Bridge) | Message to that project's **primary Pack** (`primary_pack_id`) and its **default Alpha seat** (the Pack's declared `default_alpha`, else the legacy Lead Alpha mirror) | **Cross-project.** Works even when the *same* Alpha persona leads both projects |
| `#acme-app/neon` (Multi-Pack) | Message to one specific Pack's **default Alpha seat**: inline `/<pack>` suffix, or payload `target_pack_id` / `pack_id` — **the payload field wins over the inline suffix** | **Cross-project, Pack-targeted.** Resolution stamps `resolved_pack_id` / `resolved_pack_slug`; an explicit Pack the project does not have is `404 pack_not_found` |
| `#acme-app/@backend`, `#acme-app/neon/@ui` (Domain-Alpha seat) | Message to one **registered seat** of a Pack: inline `/@handle` suffix (with an optional `/<pack>` scope), or payload `target_alpha_handle` — two *different* explicit handles are `409 alpha_target_conflict`, never a silent pick | **Cross-project, seat-targeted.** Resolution stamps `to_alpha_handle` / `to_alpha_domain`; malformed syntax `400 bridge_target_invalid`, a handle that does not normalize `400 alpha_target_invalid`, unknown handle `404 alpha_target_not_found`, a handle seated in several Packs without a Pack scope `409 ambiguous_alpha_target` |
| `#den` (Den Lead Bridge) | Escalation to the singleton **Level 4 Den Lead (Meta-Alpha)** (`den-lead.json`) | **Project Alpha -> All Projects Den Lead.** Reserved slug (cannot be used by a normal project). An explicit `/@handle` must name the Den Lead, else `404 alpha_target_not_found` |

Use `@handle` when you want a peer Alpha's brain *inside your own project*. Use `#project` (this skill) when another project must actually **do or know** something. Dispatch resolves `(to_project_id, to_project.lead_thread_id)` — never a bare handle — so AcmeApp-Sara cleanly reaches WolfePack-Sara's separate thread. With Multi-Pack addressing, `#acme-app/neon` (or `"target_pack_id":"pack_neon"` in the payload) resolves that Pack's seat and mirrors its Lead Alpha onto the target fields, so the memo lands in the Neon Pack's inbox even when the primary Pack runs a different stack. Seat addressing extends the same idea one level down: `#acme-app/@backend` (or `"target_alpha_handle":"backend"` in the payload) resolves AcmeApp's registered **backend domain-Alpha seat** and stamps it on the record, while bare `#acme-app` keeps landing on the Pack's **default** seat exactly as before — on a legacy Pack the default seat *is* the lead mirror, so pre-existing callers are unaffected.

## Channel vs. DM vs. Council vs. Bridge (Zero-Wake Etiquette)

Four ways to reach another mind, ordered by how much they interrupt. Pick the smallest one that works:

| Mechanism | Scope | Interruption | Cost | Use it for |
| --- | --- | --- | --- | --- |
| **Channel** (`#init-<epic>`, `#sys-*`) | Whole project, durable log | **Zero-Wake by default** — a post disturbs nobody | **0 tokens** | Milestones, handoffs, decisions, 1-level replies, emoji reactions |
| **DM** (`POST /api/sessions/<id>/reply`) | One session's thread | Queues/wakes that one session's next turn | ~1 target turn | A direct question or assignment to a specific agent |
| **Council** (`@handle` consult) | Your project only | Read-only second opinion in a fresh seat | Bounded consult tokens | A peer's brain inside *your* cwd without disturbing a live thread |
| **Bridge** (this skill) | Cross-project | Inbox: async, no wake · Dispatch: wakes the target Alpha | Inbox ~50 tokens · Dispatch real spend | Another project must do or know something |

**Channel Zero-Wake rules** (server-enforced, spec §4.1–§4.3):

- A channel post wakes **nobody** unless the body carries an explicit `@handle` on a `note`/`handoff` message *and* waking was allowed. `scripts/channel-post.py` sends `no_wake: true` by default; `--allow-wake` is the explicit opt-in.
- A permitted wake is bounded: `<= 2` agent targets per post (3 for a human), a `<= 10` message / `<= 2 KB` unread delta, plus the channel's hop-limit and cooldown.
- Mentions inside `code` spans or fenced blocks never wake anyone.

### Quick recipe: `scripts/channel-post.py` (0-token channel helper)

Stdlib-only CLI (run from the repo root); reads `WOLFEDEN_URL`, `WOLFEDEN_THREAD_TOKEN`, `WOLFEDEN_PROJECT_ID` and `WOLFEDEN_THREAD_ID` from the env (`--url/--token/--project/--thread` override). It never prints the token. Exit codes: `0` ok · `2` usage · `1` HTTP/network.

```bash
# What channels exist (slug, id, name, unread)
python scripts/channel-post.py --list

# Milestone / handoff post — Zero-Wake, 0 tokens
python scripts/channel-post.py --channel '#init-wp-m2a' --body 'PR #41 merged; CI green' --kind milestone --bead wp-m2a.4

# 1-level thread reply, and a 0-token reaction
python scripts/channel-post.py --channel init-wp-m2a --body 'On it' --parent-msg msg_123
python scripts/channel-post.py --channel '#init-wp-m2a' --react '👍' --msg-id msg_123

# The only way to wake someone: explicit --allow-wake plus @handles
python scripts/channel-post.py --channel '#init-wp-m2a' --body 'Blocked on a schema call' --mentions '@wolfe' --allow-wake
```

Notes: `--channel` accepts `#slug`, `slug` or a `ch_...` id (slugs resolve via `GET /api/channels`; reactions live on `POST /api/channels/<id>/react`). `--kind` takes `note|milestone|handoff|decision|alert` — the server stores `milestone/decision/alert` as `note` with `meta.semantic_kind` keeping the label. `--body-file <path|->` reads a file or stdin; `--refs a,b` attaches references (max 20; `--bead <id>` is shorthand); `--dry-run` prints the resolved URL + payload without posting; `--json` is for machines. Bodies cap at 4,000 UTF-8 bytes.

## Decision rubric: Inbox (default) vs Direct Dispatch (urgent only)

### Project Inbox — DEFAULT

`POST /api/projects/<target>/bridge/inbox`

- **Use for:** bug reports, non-blocking feature requests, FYIs, work handoffs, "here's the interface you'll need next week".
- **Behaviour:** appends to the target's `inbox.json` + the global `bridge-log.jsonl`. **Does not wake the target Alpha.** ~50 tokens, zero interruption.
- The target Alpha sees a one-line header on its next turn: `[Project Inbox: 2 unread cross-project memo(s) — check GET /api/projects/<id>/bridge/inbox]`, and can read them with `GET .../bridge/inbox?status=unread`. WolfeDen shows an unread pill on that project in the rail.
- **If in doubt, use the Inbox.** It is cheap, async, and never derails another project's active work.

### Direct Async Dispatch — URGENT ONLY

`POST /api/projects/<target>/bridge/dispatch`

- **Use ONLY when:** you are blocked on an active task, you are verifying a breaking cross-repo contract, or you are handling an urgent incident.
- **Behaviour:** resolves the target's seat thread — the addressed `@handle` when you named one, else the resolved Pack's **default Alpha seat** — and delivers a bounded envelope into that live thread (the envelope opens with a `to: @handle (name) domain:<domain>` line). If the **default** seat has no live thread (never launched, stopped, or archived), it **boots a fresh seat** for `target.lead_alpha_handle` in `target.root_cwd` using `target.model_stack_id`. That costs real tokens on someone else's stack — spend it deliberately. A dispatch aimed at a **non-default** registered seat whose thread is not live returns **`409 alpha_seat_offline`** instead — WolfeDen never boots the Pack Lead as a fallback for somebody else's seat.
- **Built-in safeguards (do not try to work around them):**
  - **Hop-limit loop breaker:** `hop_count <= bridge_policy.max_dispatch_hops` (default **2**). Exceeding it returns `429 bridge_hop_limit_exceeded`. This exists to stop Alpha A ↔ Alpha B ping-pong.
  - **Cooldown:** `bridge_policy.dispatch_cooldown_sec` (default **30s**). A second dispatch inside the window returns `429 bridge_cooldown_active` with `retry_after_sec`.
  - Incoming dispatch can be refused wholesale by `bridge_policy.allow_incoming_dispatch: false` (and the Inbox by `allow_incoming_inbox`).
- **Never dispatch in reply to a dispatch or a bridge message.** Answering a bridge message with another dispatch is exactly the loop the hop limit exists to break — use the reply endpoint instead (below).

## Multi-Pack routing: failover & simultaneous mode

A project's `pack_policy` governs how its Packs are used: `mode` is `single`, `failover`, or `simultaneous`, with `routing` (default `priority_or_label`; also `priority`, `label`, `round_robin` — Beads compete for Packs by priority or label affinity, and the `pack_id` on a Bead link pins one), `auto_failover` (default `false`), and `failover_quota_pct` (default **90**, the primary Pack's quota ceiling that trips failover).

- **`single`** — one Pack; address it as `#<project>` or `#<project>/<pack>`.
- **`failover`** — when the primary Pack peaks past `failover_quota_pct` (with `auto_failover`), `POST /api/projects/<id>/failover` drains the current primary Pack and promotes the next healthy standby Pack. Restricted to **Human/CEO or the Den Lead**; on `human_only` projects the Den Lead is refused with `403 human_approval_required`. Body: `{"target_pack_id": "...", "reason": "...", "notify_lead": true, "wake_lead": true}` — `notify_lead` / `wake_lead` optionally notify or boot the standby Pack's Lead Alpha.
- **`simultaneous`** — two or more active Packs compete: each Bead routes by priority/label affinity (`pack_id` on its link) or to an explicit `#<project>/<pack>` seat.

Reading one Pack's inbox: `GET /api/projects/<id>/bridge/inbox?status=unread&pack_id=<pack>`.

## Domain-Alpha seats: defaults, explicit addressing & sovereignty

A Pack's roster (`domain_alphas`, max **16** seats per Pack) registers specialist Alphas beside the Lead Alpha Seat. Each seat carries a `@handle` (lowercase letters, digits, `-`/`_`, max 24 chars), a `domain` (e.g. `backend`, `ui`), a `label_affinity` label list (compat alias `labels`), an optional bound `thread_id`, and a `role` that is **registration metadata, never authority**. The Human/CEO edits the roster in the Project Drawer → **Packs** tab; every other viewer is read-only, and a seat's `model_stack_id` only ever changes through the stack-proposal flow below.

- **Default mailbox.** Bare `#<project>` / `#<project>/<pack>` always resolves the Pack's **default Alpha seat**: the declared `default_alpha` wins, else the legacy lead mirror (`lead_alpha_handle` / `lead_thread_id`), else the first registered seat. A legacy Pack derives exactly one effective seat from its lead fields, so its stamped records are identical to the pre-seat behavior.
- **Explicit seats.** `#<project>/@<handle>`, `#<project>/<pack>/@<handle>` or payload `"target_alpha_handle":"<handle>"` address one registered seat. Explicit handles are matched **strictly** — one that does not normalize is `400 alpha_target_invalid` (never coerced to a similar seat). Zero matches: `404 alpha_target_not_found`. A handle seated in several Packs without a Pack scope: `409 ambiguous_alpha_target`. Inline suffix and payload field naming two different handles: `409 alpha_target_conflict`. There is **never a silent fallback** to another seat.
- **Stamps.** A seat-resolved message records `to_alpha_handle` / `to_alpha_domain`, and the dispatch envelope opens with `to: @handle (name) domain:<domain>`, so the recipient and the audit log both know which seat a memo was for.
- **Offline seats.** Dispatch wakes the seat's bound thread. The **default** seat still auto-boots when offline (legacy behavior); dispatching to any **other** registered seat whose thread is not live is `409 alpha_seat_offline`. The Inbox needs no live thread — the seat reads memos on its next turn.
- **Ready-queue routing.** The Ready-Queue watcher routes a project's ready Beads across its primary Pack's live idle seats by **label affinity** (seat `label_affinity` + domain tokens vs Bead labels; deterministic scoring — affinity hits, then default, then registration order). It still never spawns Betas or Pups.
- **Den Lead sovereignty covers every live seat.** `403 live_lead_seat_exists` fires when **any** registered seat of the target Pack has a live thread — not just the Lead Alpha. The response carries that Pack's `pack_id` / `pack_slug` plus the live seat's `alpha_handle`, and the message names the seat kind ("Lead Alpha" vs "Alpha" seat).
- **Hops & cooldown are unchanged:** `max_dispatch_hops` (default 2) and `dispatch_cooldown_sec` (default 30s) apply per dispatch exactly as before, whichever seat you address.

## Payload: keep it tight

Both modes take the same envelope. Cross-project handoffs are billed to someone else's quota, so brevity is a courtesy *and* a policy:

```json
{
  "kind": "bug_report",
  "priority": "normal",
  "subject": "Archive state resets on page reload",
  "body": "Users hit archive resets after refresh. Repro: archive 2 threads, F5.",
  "refs": ["PR#41", "packages/wolfeden/server.py:1204"]
}
```

| Field | Allowed | Limit |
| --- | --- | --- |
| `subject` | free text | **<= 120 chars** (aim <= 80) |
| `body` | free text | **<= 4000 chars** (keep concise; link via refs instead of pasting logs) |
| `kind` | `question` \| `bug_report` \| `request` \| `handoff` \| `fyi` | — |
| `priority` | `low` \| `normal` \| `high` \| `urgent` | — |
| `refs` | file paths, PR links, commit SHAs | concrete, not "the server code" |

- State the **ask** in the first sentence, then the minimum repro or context. Link, don't paste: a 3-line repro plus `refs` beats a 400-line log.
- Recipients can answer with a compact reply that lands back in your thread, so write so a one-paragraph answer is possible.

## Recipes

Every call carries your caller identity. Set these once in your session:

```bash
# Exported into every project-scoped Alpha seat by WolfeDen
: "${WOLFEDEN_URL:=http://127.0.0.1:4100}"
AUTH=(-H "Authorization: Bearer $WOLFEDEN_THREAD_TOKEN")
```

### 1. Discover a target project (do this before your first bridge)

```bash
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/projects/directory"
# -> { "projects": [{ "id", "slug", "name", "status", "lead_alpha_handle", "description" }] }
```

Names, slugs, statuses and Lead Alpha handles only — **no internal threads or Pups**. The `<target>` segment on bridge endpoints accepts either the project **ID** (`proj_a1b2c3d4`) or its **slug** (`acme-app`) (while `<bridge_id>` on reply routes is always the `brg_...` record ID).

### 2. Drop an async memo (default path)

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/acme-app/bridge/inbox" \
  -d '{"kind":"handoff","priority":"normal",
       "subject":"Shared auth helper moved to packages/auth",
       "body":"Your import path changes next release. Update call sites before the 1.4 cut.",
       "refs":["packages/auth/__init__.py","PR#41"]}'
```

Multi-Pack: aim the memo at one Pack's seat with a payload `target_pack_id` (it wins over an inline
`#acme-app/neon` suffix); the response echoes `to_pack_id`:

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/acme-app/bridge/inbox" \
  -d '{"kind":"handoff","subject":"Neon Pack: auth helper moved",
       "target_pack_id":"pack_neon",
       "body":"Your import path changes next release. Update call sites before the 1.4 cut.",
       "refs":["packages/auth/__init__.py"]}'
# 404 pack_not_found when the project has no such Pack
```

Seat-targeted: aim the memo at one registered domain Alpha with a payload `target_alpha_handle`
(it must agree with an inline `#acme-app/@backend` suffix — two different handles are `409 alpha_target_conflict`):

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/acme-app/bridge/inbox" \
  -d '{"kind":"request","subject":"Backend seat: freeze the /api/ingest contract",
       "target_alpha_handle":"backend",
       "body":"Confirm the v2 envelope before Friday so my migration can ship.",
       "refs":["migrations/0042_ingest.sql"]}'
# 404 alpha_target_not_found | 400 alpha_target_invalid | 409 ambiguous_alpha_target (add /<pack> scope)
```

### 3. Wake the target Alpha (urgent only)

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/acme-app/bridge/dispatch" \
  -d '{"kind":"question","priority":"urgent",
       "subject":"Blocked: is /api/ingest payload shape frozen?",
       "body":"My migration assumes the v2 envelope. Confirm before I ship, or I revert.",
       "refs":["migrations/0042_ingest.sql"]}'
# 429 bridge_hop_limit_exceeded | 429 bridge_cooldown_active (retry_after_sec)
# 409 alpha_seat_offline when the addressed non-default seat's thread is not live
```

To wake one seat instead of the default mailbox, add `"target_alpha_handle":"backend"` (or target
`#acme-app/@backend`); the default seat still auto-boots when offline, a non-default seat never does.

### 4. Read what arrived for you

```bash
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/projects/$WOLFEDEN_PROJECT_ID/bridge/inbox?status=unread"
# status=unread | all; optional &pack_id=<pack> filters to one Pack's memos
```

### 5. Reply (this is how you answer a bridge message — never re-dispatch)

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/$WOLFEDEN_PROJECT_ID/bridge/brg_7a4e10/reply" \
  -d '{"status":"replied","reply":"Frozen as of v2. Ship the migration."}'
# status: replied | acknowledged | dismissed
```

The reply is routed compactly back into the **sender's** thread. Use `acknowledged` when you have read it and will act later, `dismissed` when it needs no action, `replied` when you have answered.

### 6. Audit trail

```bash
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/bridge/log?limit=50"
```

The audit feed of cross-project exchanges (filtered to what your caller may see). Everything here is CEO-auditable — write memos you would be happy to have read aloud.

### 7. Escalate to the Level 4 Den Lead (`#den`)

Any Project Lead Alpha can drop an async memo or urgent dispatch to the reserved `#den` virtual target to escalate cross-project blockers, portfolio dependencies, or Tier-2 permission prompts:

```bash
# Async escalation (default)
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/den/bridge/inbox" \
  -d '{"kind":"request","priority":"normal",
       "subject":"Cross-project contract sync needed",
       "body":"AcmeApp needs the v2 webhook payload frozen before Friday.",
       "refs":["docs/specs/den-lead-meta-alpha-spec.md"]}'

# Urgent escalation (wakes live Den Lead seat)
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/den/bridge/dispatch" \
  -d '{"kind":"request","priority":"urgent",
       "subject":"Blocked on Tier-2 permission rule",
       "body":"Need Bash(pytest:*) approved on #acme-app to unblock release."}'
```

When the Den Lead replies via `POST /api/projects/den/bridge/<bridge_id>/reply`, WolfeDen routes the reply directly back into your Project Alpha seat.

## Level 4 Den Lead Guardrails (`WOLFEDEN_SCOPE=den`)

When operating as the **Den Lead** (`tier: "den_lead"`):

- **Sovereign Project Alphas (`only_when_no_live_lead`), enforced per Pack:** Coordinate with projects via `POST /api/projects/<slug>/bridge/inbox` or `/dispatch`. A direct reply (`POST /api/sessions/<id>/reply`) or Beta/Pup launch (`POST /api/runs/launch` with `project_id`) into a Pack that already has **any live registered seat** — its Lead Alpha or any domain-Alpha seat — returns **`403 live_lead_seat_exists`** carrying that Pack's `pack_id` / `pack_slug` plus the live seat's `alpha_handle`; the message names the seat kind ("Lead Alpha" vs "Alpha" seat). An explicit `pack_id` whose Pack has no live seat — or the project's primary Pack while offline — may receive a direct wake, audited in `bridge-log.jsonl` with `mode: "den_direct_wake"` and stamped with `to_pack_id`.
- **Cross-project Tier-2 permission solver:** Inspect pending approvals across all projects with `GET /api/approvals`, and resolve Tier-2 prompts for Project Alphas, Betas, or Pups on non-`human_only` projects via `POST /api/sessions/<id>/approvals/<req_id>`, `POST/DELETE /api/projects/<id>/permissions/rules`, or safe `extra_dirs`/preset updates via `PATCH /api/projects/<id>`.
- **Human CEO walls stay absolute (`403 human_approval_required`):** Den Lead can never approve Tier-3 items (secrets, safety checks, out-of-fence writes, destructive/external commands), override `human_only` projects, directly mutate `model_stack_id` (submit a stack proposal instead), resolve stack proposals, or call `PATCH /api/den-lead` / `POST /api/den-lead/launch`.

## Proposing a Model Stack change (the user owns spend)

You may **propose** a stack switch; you may never switch one silently. The Human approves or dismisses in one click.

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/$WOLFEDEN_PROJECT_ID/stack-proposal" \
  -d '{"proposed_stack_id":"neon",
       "rationale":"Claude weekly quota at 88%; Neon handles this UI refactor at zero extra API cost.",
       "est_cost_impact":"Saves ~$12/wk in Claude overage"}'
```

- One pending proposal per project; a new proposal replaces the previous pending one.
- Only Alphas or Human may propose (`beta`/`pup` -> `403 alpha_only`); an Alpha cannot propose for another project.
- The Human resolves it with `POST /api/projects/<id>/stack-proposal/resolve` (`{"decision":"approve"|"dismiss"}`), which updates `model_stack_id` and notifies your thread.
- **Approval also cuts over registered seats.** Approving atomically switches the project and its **primary Pack** onto the approved stack, updates every registered seat's `model_stack_id`, then hands each **live** seat thread onto the new stack's Alpha model through the durable takeover pattern (spawn `<handle> · Stack Cutover`, mark the old thread `rotated_to`, rebind the seat) and logs one `stack_cutover` pack event with the per-seat results (`handed_off` / `already_on_stack` / `spawn_failed`). Retries are idempotent — a seat already on the stack is never re-spawned; legacy Packs without registered seats are untouched (their lead picks the new stack up at its next launch). A dismissal changes nothing and wakes nobody.
- **Rationale is the product.** Say what the current stack is failing at, what the new one fixes, and the cost delta. "It feels faster" gets dismissed.

## Tier-2 delegated permissions (stop babysitting your Pups)

Routine Pup permission prompts route to you (or the Pup's parent Beta) instead of the Human. Answer them from your Alpha session:

```bash
# 1. See what is waiting on this project
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/projects/$WOLFEDEN_PROJECT_ID/approvals"

# 2. Decide
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/sessions/<pup_id>/approvals/<req_id>" \
  -d '{"action":"allow_for_project","reason":"standard test runner for this repo"}'
```

- **Actions:** `allow_once` (this call only), `allow_for_project` (persists a normalized safe rule to the project's `permissions.json`, so no future Pup asks again), `deny`, `escalate_to_human`.
- **Prefer `allow_for_project`** for anything a sane engineer would call routine — that is the whole point of the tier. It is logged in the project audit history with a one-click CEO **Revoke**.
- Inspect and extend the project rule set:
  - `GET /api/projects/$WOLFEDEN_PROJECT_ID/permissions` — delegation mode, active rules, audit history, preset catalog.
  - `POST /api/projects/$WOLFEDEN_PROJECT_ID/permissions/rules` — add a project rule (`{"rule": "...", "reason": "..."}`).
- **Delegation modes** (`project.permission_delegation.mode`): `beta_delegated` (default), `alpha_auto` (Alpha only), `human_only`.
- **Pups can never approve permissions** — `403` server-side, including their own requests.

### Tier 3 is never yours to approve

These stay **human-only** and cannot be saved as project rules, no matter how routine they look:

- Secrets and credentials (`.env`, `staging.env`, `.ssh`, `.aws`, key files).
- Safety-check escalations.
- **Writes outside the project fence** (`root_cwd`, worktrees, `rw` `extra_dirs`).
- Destructive or external-impact commands (`git push --force`, `git reset --hard`, `sudo`, cloud/prod writes, billing or account mutations).

Attempting them returns `403 human_approval_required`. Do not escalate a Tier-3 ask through the bridge to another Alpha hoping for a different answer — send it to the Human, or drop it.

## Rules of thumb

- **Inbox by default; dispatch only when blocked right now.** One dispatch per genuine blocker, never a status ping.
- **Answer bridge messages with the reply endpoint**, never with another dispatch — that is the loop the hop limit exists to break.
- **Betas escalate, Alphas bridge.** If a Beta asks you to bridge on its behalf, that is the correct flow; do it yourself.
- **Name the project, not just the persona** (`#acme-app`, not `@sara`) whenever a project boundary is involved.
- **Address the seat that owns the work.** On a Pack with a roster, `#project/@handle` reaches the domain Alpha responsible for that area; bare `#project` is the default mailbox. Before dispatching to a non-default seat, confirm its thread is live — `409 alpha_seat_offline` means it is not, and WolfeDen will not boot the Pack Lead instead.
- **Never bridge secrets, credentials, or full logs.** Memos are persisted to disk and audited.
- **Check the Inbox before you dispatch** — your answer may already be sitting there unread.
