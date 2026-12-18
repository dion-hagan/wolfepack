# Changelog

All notable changes to WolfePack are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.1.3] - 2026-12-18

### Changed

- **Inline-Anchored Completed Checklists:** Active task checklists still float in the bottom dock while a job is running, then automatically anchor inline in the chat transcript right where the work finished (on all-terminal steps, turn end, or next user message) instead of sticking to the bottom of the chat on later turns.

## [1.1.2] - 2026-12-18

### Changed

- **Cross-Provider Skill Sync & `create-skill` (`skills/create-skill/SKILL.md`, `scripts/sync-skills.py`):** Added a canonical cross-provider skill validator and synchronizer that fans all WolfePack skills out to Claude Code (`~/.claude/skills/`), Antigravity (`~/.gemini/config/plugins/wolfepack/` with `plugin.json` + standing `rules/AGENTS.md`), and Codex CLI (`~/.codex/skills/`), added repo-level `.agents/skills.json`, and wired `install.ps1`, `install.sh`, `setup.py`, and `howl install` so skills never go dark on Antigravity/Neon or Codex again.
- **1-Line Assistant Snippet Fallback:** Threads without an explicit `status_preview` now automatically show a dimmed iMessage-style 1-line plain-text snippet of their last assistant reply across Claude, Antigravity, and Harness sessions (stripping markdown, code fences, ANSI, and bidi chars; explicit agent previews always take priority).
- **Inline Approval Refusal-Card & CCR `local-vllm` Hardening:** Non-protected refusal cards now always offer an editable Rule input + `Allow & Retry` / `Allow & Save` inline (downgrading `Open Permissions Settings` to a secondary link), added `Skill(<name>)` and safe chained-`Bash` rule suggestions in `permissions.py`, and hardened warm/cold CCR env vars so `--permission-prompt-tool=stdio` flows cleanly without middleware stdin interference.

## [1.1.1] - 2026-12-18

### Changed

- **iMessage-Style Agent Status Previews:** Added single-line sidebar thread previews with smooth right-edge fade truncation between the thread title and tags/usage row, warm amber accent on `action`/`blocked` items, Thread Tag Visibility toggle (default ON), atomic `POST /api/sessions/<id>/preview` + `POST /api/preview` endpoints with live SSE push and Auto-Compact/Handoff preservation, `WOLFEDEN_URL` propagation across runtimes, `scripts/set-preview.py`, and the `thread-preview` skill (`skills/thread-preview/SKILL.md`).
- **Atomic Per-Thread Archive & Pin:** Replaced stale full-array overwrites with locked per-thread `/archive` and `/pin` endpoints, monotonic `prefs_version` guards, alias symmetry, and SSE sync so archived threads no longer resurrect.
- **Antigravity CLI Neon Pup Nesting:** Extended `antigravity_store.py` to scan `~/.gemini/antigravity-cli/brain/` alongside IDE brains with cycle protection and deduplication so Neon subagent Pups nest under their parent thread in the sidebar.

## [1.1.0] - 2026-12-18

### Changed

- **Live Approval Prompts (Phases 1 & 2):** Persistent permissions store, Settings -> Permissions UI, refusal cards, `--add-dir` extra directories, CCR/Ollama unified warm-worker routing, and live mid-turn stdio approval prompts with pinned Approval Required banner and sidebar Needs Approval badge.
- **Seamless In-Place Auto-Compact:** Warm-worker compaction without spawning replacement threads, preserving thread identity, roster titles, and parent links.
- **Reliable Parent-Child Thread Nesting:** Explicit `parent_id` persistence across harness/Antigravity runs and scoped fallback nesting.
- **Council & Multi-Provider Upgrades:** Lifted council participation restrictions with initial context seeding, live streaming council turns, message queueing, Projects organization, cross-platform `howl` CLI, Antigravity (`agy`) live tool steps & plan runner, and Smart Pack Advisor failover.
- **Usage, Guardrails & UI Polish:** Weekly plan limit %, over-leverage/burn-rate workload guard, agent sender attribution, live task checklist, inline thinking/tool work groups, and refreshed README & pixel-art banner.

## [1.0.0] - 2026-12-17

### Added

- **Warm Conversation Streaming & Context Handoff (Milestone 1):** Persistent warm `stream-json` session pool, live context window usage meter, and 1-click Alpha handoff guardrails.
- **Multi-Provider Pack Profiles (Milestone 2):** Configurable Pack profiles with multi-provider adapters and guided provider setup.
- **Alpha Roster & Alpha-to-Alpha Councils (Milestones 3–4):** Named Alpha roster management and structured Alpha-to-Alpha council deliberations.
- **`/init` Alpha Onboarding (Milestone 5):** Guided `/init` Alpha onboarding workflow for fast workspace and pack initialization.
- **SemVer & Release Channels (Milestone 6):** Canonical `VERSION` and `CHANGELOG.md` tracking, maintainer release CLI (`scripts/release.py`), and channel-aware updater (`scripts/update.py` supporting `stable`, `beta`, and `latest`).
