---
name: project-bridge
description: >-
  Cross-project Alpha-to-Alpha communication for WolfeDen Project Packs. Use in a
  Project Lead Alpha session whenever work needs another project: dropping an async
  Inbox memo, sending an urgent Direct Async Dispatch that wakes the target project's
  Lead Alpha Seat, looking up a project via the directory, proposing a Model Stack
  switch, or answering Tier-2 delegated Pup permission approvals.
---

# Alpha-to-Alpha Project Bridge (`project-bridge`)

WolfeDen runs **one isolated Pack per project** (one Lead Alpha Seat + project-local Betas & Pups, its own memory, Model Stack, and filesystem/API fence). This skill is how a **Project Lead Alpha** talks to another project without either pack leaking context.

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
| `#wolfepack`, `#beatstash` (Bridge) | Message to that project's single **Lead Alpha Seat** (`project.lead_thread_id`) | **Cross-project.** Works even when the *same* Alpha persona leads both projects |
| `#den` (Den Lead Bridge) | Escalation to the singleton **Level 4 Den Lead (Meta-Alpha)** (`den-lead.json`) | **Project Alpha -> All Projects Den Lead.** Reserved slug (cannot be used by a normal project) |

Use `@handle` when you want a peer Alpha's brain *inside your own project*. Use `#project` (this skill) when another project must actually **do or know** something. Dispatch resolves `(to_project_id, to_project.lead_thread_id)` — never a bare handle — so BeatStash-Sara cleanly reaches WolfePack-Sara's separate thread.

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
- **Behaviour:** resolves the target's **live Lead Alpha Seat** and delivers a bounded envelope into that live thread. If no live seat exists (never launched, stopped, or archived), it **boots a fresh seat** for `target.lead_alpha_handle` in `target.root_cwd` using `target.model_stack_id`. That costs real tokens on someone else's stack — spend it deliberately.
- **Built-in safeguards (do not try to work around them):**
  - **Hop-limit loop breaker:** `hop_count <= bridge_policy.max_dispatch_hops` (default **2**). Exceeding it returns `429 bridge_hop_limit_exceeded`. This exists to stop Alpha A ↔ Alpha B ping-pong.
  - **Cooldown:** `bridge_policy.dispatch_cooldown_sec` (default **30s**). A second dispatch inside the window returns `429 bridge_cooldown_active` with `retry_after_sec`.
  - Incoming dispatch can be refused wholesale by `bridge_policy.allow_incoming_dispatch: false` (and the Inbox by `allow_incoming_inbox`).
- **Never dispatch in reply to a dispatch or a bridge message.** Answering a bridge message with another dispatch is exactly the loop the hop limit exists to break — use the reply endpoint instead (below).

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
| `body` | free text | **<= 1200 chars** (aim <= 600) |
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

Names, slugs, statuses and Lead Alpha handles only — **no internal threads or Pups**. The `<target>` segment on bridge endpoints accepts either the project **ID** (`proj_a1b2c3d4`) or its **slug** (`beatstash`) (while `<bridge_id>` on reply routes is always the `brg_...` record ID).

### 2. Drop an async memo (default path)

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/beatstash/bridge/inbox" \
  -d '{"kind":"handoff","priority":"normal",
       "subject":"Shared auth helper moved to packages/auth",
       "body":"Your import path changes next release. Update call sites before the 1.4 cut.",
       "refs":["packages/auth/__init__.py","PR#41"]}'
```

### 3. Wake the target Alpha (urgent only)

```bash
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/beatstash/bridge/dispatch" \
  -d '{"kind":"question","priority":"urgent",
       "subject":"Blocked: is /api/ingest payload shape frozen?",
       "body":"My migration assumes the v2 envelope. Confirm before I ship, or I revert.",
       "refs":["migrations/0042_ingest.sql"]}'
# 429 bridge_hop_limit_exceeded | 429 bridge_cooldown_active (retry_after_sec)
```

### 4. Read what arrived for you

```bash
curl -sS "${AUTH[@]}" "$WOLFEDEN_URL/api/projects/$WOLFEDEN_PROJECT_ID/bridge/inbox?status=unread"
# status=unread | all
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
       "body":"BeatStash needs the v2 webhook payload frozen before Friday.",
       "refs":["docs/specs/den-lead-meta-alpha-spec.md"]}'

# Urgent escalation (wakes live Den Lead seat)
curl -sS -X POST "${AUTH[@]}" -H "Content-Type: application/json" \
  "$WOLFEDEN_URL/api/projects/den/bridge/dispatch" \
  -d '{"kind":"request","priority":"urgent",
       "subject":"Blocked on Tier-2 permission rule",
       "body":"Need Bash(pytest:*) approved on #beatstash to unblock release."}'
```

When the Den Lead replies via `POST /api/projects/den/bridge/<bridge_id>/reply`, WolfeDen routes the reply directly back into your Project Alpha seat.

## Level 4 Den Lead Guardrails (`WOLFEDEN_SCOPE=den`)

When operating as the **Den Lead** (`tier: "den_lead"`):

- **Sovereign Project Alphas (`only_when_no_live_lead`):** Coordinate with projects via `POST /api/projects/<slug>/bridge/inbox` or `/dispatch`. Direct replies (`POST /api/sessions/<id>/reply`) or Beta/Pup launches (`POST /api/runs/launch` with `project_id`) into a project that already has a live Lead Alpha seat return **`403 live_lead_seat_exists`**. Direct wakes are allowed only when the project has no live Lead Alpha seat and are audited in `bridge-log.jsonl` with `mode: "den_direct_wake"`.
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
- **Name the project, not just the persona** (`#beatstash`, not `@sara`) whenever a project boundary is involved.
- **Never bridge secrets, credentials, or full logs.** Memos are persisted to disk and audited.
- **Check the Inbox before you dispatch** — your answer may already be sitting there unread.
