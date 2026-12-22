---
name: standing-rules
description: >-
  Record, update, and remove the user's persistent standing rules and preferences in the
  2-scope ledger: the user-local ~/.wolfepack/memory/RULES.md (default for every user and
  repo) or repo-global WolfePack defaults in the wolfepack repo (maintainer/CEO opt-in
  only). Load whenever a user sets, changes, removes, or asks to remember a standing
  rule, formatting default, or workflow preference.
roles: [den_lead, alpha]
---

# Persistent Standing Rules Ledger (`standing-rules`)

Capture the rules a user wants followed across sessions, keep them bounded and deduplicated, and route
each one to the right scope. Two scopes exist; routing between them is explicit and never silent.

## 1. When to load

Trigger whenever a user **states, updates, removes, or asks you to remember** a standing rule,
formatting default, or workflow preference — "always…", "never…", "from now on…", "remember that…",
"stop doing…". Also load before fanning rules out to providers so the ledger stays bounded.

## 2. Scope routing: user-local (default) vs repo-global (opt-in only)

| | User-local (DEFAULT) | Repo-global default (OPT-IN ONLY) |
| --- | --- | --- |
| Where | `~/.wolfepack/memory/RULES.md` — git-ignored, never committed | `<wolfepack-path>/templates/antigravity-plugin-AGENTS.md` + any relevant `<wolfepack-path>/skills/` file |
| Who | Every user, every repository | Only inside the `wolfepack` repo, and only when the maintainer/CEO explicitly opts in to make the rule a global default for every WolfePack user |
| Reaches agents via | `python <wolfepack-path>/scripts/sync-memory.py` fans it out across Claude Code, Antigravity, and Codex; WolfeDen injects it compactly into the `[Session Context]` on shift rotation (`thread_rotation.py`) | `python <wolfepack-path>/scripts/sync-skills.py` (+ `--check`) fans the template and skills out to all providers |
| Lifetime | Survives compaction and shift rotation | Versioned with the repo |

- **Default to user-local.** Personal habits, machine facts, private app names, local paths, secrets,
  and hardcoded timezones (e.g. PT) never go into repo-global defaults.
- **Repo-global is opt-in.** If the scope is ambiguous while working in the `wolfepack` repo, ask the
  maintainer/CEO before touching repo-global files.

## 3. Bounded dated entries & deduplication

One line per rule:

```text
- [YYYY-MM-DD] <concise rule>
```

Optionally lead with a topic so later edits replace it cleanly in place:

```text
- [YYYY-MM-DD] **Topic**: <concise rule>
```

Keep each entry <= 220 chars, keep active entries bounded (<= 25 entries, ~400-token default budget),
and **deduplicate or replace** superseded rules instead of appending conflicting duplicates.

### User-local: add / update / remove, then sync

```bash
python <wolfepack-path>/scripts/sync-memory.py --add-rule "**Topic**: Concise standing rule."
python <wolfepack-path>/scripts/sync-memory.py --check
```

Replace a rule matched by topic, or remove one by topic:

```bash
python <wolfepack-path>/scripts/sync-memory.py --add-rule "**Topic**: Updated rule." --rule-match "Topic"
python <wolfepack-path>/scripts/sync-memory.py --remove-rule "Topic"
```

Hand-edit `~/.wolfepack/memory/RULES.md`, then fan out to all providers:

```bash
python <wolfepack-path>/scripts/sync-memory.py
python <wolfepack-path>/scripts/sync-memory.py --check
```

### Repo-global (maintainer/CEO opt-in only)

Edit `<wolfepack-path>/templates/antigravity-plugin-AGENTS.md` (and any relevant skill), then fan out:

```bash
python <wolfepack-path>/scripts/sync-skills.py
python <wolfepack-path>/scripts/sync-skills.py --check
```

## 4. Reset or clear the ledger

Reset one document (or all three) back to the **repo-default starter templates** shipped in
`<wolfepack-path>/templates/memory/`, or clear it to a minimal clean header stub:

```bash
python <wolfepack-path>/scripts/sync-memory.py --reset-defaults rules    # RULES.md -> repo default
python <wolfepack-path>/scripts/sync-memory.py --clear user        # USER.md  -> clean stub
python <wolfepack-path>/scripts/sync-memory.py --reset-defaults       # bare flag = all three
```

`<kind>` is `rules`, `user`, `memory` or `all` (bare flag means `all`). Every existing non-empty
document is snapshotted to `~/.wolfepack/memory/backups/<KIND>-YYYYMMDDTHHMMSSZ.md` **before** it is
replaced, so a reset is always reversible. Resets are validated against each document's token budget
first — an over-budget template is refused (exit 1) and nothing is written. Add `--no-sync` to skip
the provider fan-out.

The same operation is exposed over HTTP for the WolfeDen UI:

- `GET /api/memory/defaults` — read-only, unauthenticated. Returns, per kind,
  `default_content` / `default_tokens` / `current_content` / `current_tokens` / `matches_default`, so
  the editor can show what a reset would restore and whether the current doc still matches.
- `POST /api/memory/reset` — **Human/CEO only** (agents get `403 human_approval_required`; demo mode
  `403`). Body `{"kind": "rules|user|memory|all", "mode": "default|clear", "confirm": true,
  "sync": true}`; a missing `confirm: true` is `400 confirm_required`. Resets and clears the requested
  document(s) with the same timestamped backups, then returns the refreshed memory state.

## 5. Hygiene reminders

- UTF-8 **without BOM**, LF line endings.
- Use the `<wolfepack-path>` placeholder in committed docs — never a hardcoded checkout path.
- Never read or write `.env`, secrets, or keys into rules; a path to a secret file is fine, the secret is not.
- Only generalized, scrubbed rules become repo-global; everything personal stays in the git-ignored user-local store.

## 6. Lean RULES.md Hygiene

Skill-invocation triggers never belong in `RULES.md` prose. They live in deterministic
plumbing instead: PreToolUse hooks (`hooks/skill_nudge.py`), skill frontmatter
(`roles:` / `tiers:`, read by `packages/wolfeden/skill_catalog.py` and validated by
`scripts/sync-skills.py`), and KV-cache-safe user-side hints
(`build_user_side_skill_hints`, capped and role-scoped so the system prompt stays
static). Keep `RULES.md` to the user's preferences and facts only, inside the bounded
dated-entry budget above. Tool Search stays deferred until long-tail third-party
plugins make it worthwhile (`wp-3qi`, >40 skills); until then the synced catalog and
its role filter are the single discovery path.
