## At a Glance

**Skills & Standing Rules** turn hard-won lessons into durable, cross-provider muscle memory. A **Skill** (`SKILL.md`) is a reusable multi-step playbook; a **Standing Rule** (`RULES.md`) is a persistent dated preference or operational invariant. Author either once, and WolfePack's sync scripts fan it out mechanically across **Claude Code**, **Antigravity (Neon)**, and **Codex CLI** so every provider obeys the exact same playbook.

## Mental Model & Story

If you switch between Claude Code, Gemini / Antigravity, and Codex during a week—or fail over automatically when one provider nears its quota—the fastest way to lose trust is **instruction drift**. You teach Claude a critical build gotcha on Monday, fail over to Antigravity on Wednesday, and watch Antigravity repeat the exact same mistake because your note lived inside a single provider's private dotfile.

WolfePack solves drift with two crisp, cleanly separated ledgers:
1. **Skills (`skills/<kebab-name>/SKILL.md`):** Focused, task-triggered playbooks (like `beads-tasks`, `delegate-worker`, `source-index`, `retro`, or `ui-ux-deep-dive`). Agents load a skill *only* when the task matches—keeping baseline system prompts lean—and when an agent discovers a repeatable recovery workflow, `/propose-skill` queues a draft in WolfeDen's **Skill Curator** for 1-click CEO approval and multi-provider sync.
2. **Two-Scope Standing Rules (`RULES.md`):**
   - **User-local (default for every user & repo):** Personal preferences (formatting defaults, timezone conventions, preferred card styles) live in git-ignored `~/.wolfepack/memory/RULES.md` as concise dated entries (`- [YYYY-MM-DD] ...`), fanned out via `sync-memory.py` and injected compactly into `[Session Context]` on shift rotation.
   - **Repo-global defaults (maintainer opt-in only):** Shared engineering invariants synced via `sync-skills.py` to `~/.claude/rules/`, `~/.gemini/config/plugins/wolfepack/rules/AGENTS.md`, and `~/.codex/AGENTS.md`.

## Visual Diagram

[[CONCEPT_VISUAL]]

## How to Use It

1. **Tell your Alpha "remember this as a standing rule"** whenever you establish a lasting preference—it writes a bounded, deduplicated entry in `~/.wolfepack/memory/RULES.md` and runs `sync-memory.py`.
2. **Author or update a Skill once** under `skills/<kebab-name>/SKILL.md`, then run `python scripts/sync-skills.py` and verify parity with `python scripts/sync-skills.py --check`.
3. **Review drafted Skills in `Command → Memory → Skill Curator`** to promote recurring hard-won playbooks across every provider in one click.
4. **Update superseded rules instead of piling up contradictions.** Standing Rules stay short and conflict-free so every agent reads them cleanly on shift start.

## Rules of Thumb

- **Never edit only one provider's skill folder.** Always edit the canonical source and run the sync script so Claude, Antigravity, and Codex stay 100% aligned.
- **Keep personal habits strictly user-local.** Private preferences, local paths, and personal defaults belong in `~/.wolfepack/memory/RULES.md`, never committed to shared repo defaults.
- **Load skills on demand, keep standing rules tiny.** Detailed procedures belong in a `SKILL.md` loaded when relevant; only universal invariants belong in always-loaded Standing Rules.
- **Verify with `--check`.** One 1-second check confirms zero drift across all active runtimes.

## Related Concepts

See how Standing Rules carry across shift handoffs in [Threads](/docs/concepts/threads), how guardrails complement rules in [Permissions & Guardrails](/docs/concepts/permissions-guardrails), and how [Alpha](/docs/concepts/alpha) enforces team playbooks.
