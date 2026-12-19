---
name: create-skill
description: >-
  Author, validate, and synchronize a WolfePack skill across every active agent
  runtime (Claude Code, Antigravity/Neon, Codex CLI, and workspace .agents/).
  Use whenever creating a new skill, updating an existing skill, or diagnosing
  why a skill is visible in one provider (like Claude Code) but missing in
  another (like Antigravity or Codex).
---

# Create & Sync a Cross-Provider WolfePack Skill (`create-skill`)

## Why this skill exists (The Cross-Provider Discovery Gap)

WolfePack runs agents across multiple runtimes at once, and **each runtime discovers global skills from a different directory**:

| Runtime | Global Skill Location | Always-On Rules Location |
|---|---|---|
| **Claude Code** (incl. CCR / Basalt / vLLM via Claude CLI) | `~/.claude/skills/<name>/SKILL.md` | `~/.claude/rules/wolfepack-standing-rules.md` (plus `~/.claude/CLAUDE.md`) |
| **Antigravity** (`agy` / Neon / Gemini) | `~/.gemini/config/plugins/wolfepack/skills/<name>/SKILL.md` | `~/.gemini/config/plugins/wolfepack/rules/AGENTS.md` |
| **Codex CLI** (`codex` / OpenAI) | `~/.codex/skills/<name>/SKILL.md` | `~/.codex/AGENTS.md` (managed block) |
| **Repo / Workspace Discovery** | `<wolfepack>/.agents/skills.json` -> `skills/` | `CLAUDE.md`, `agents/*.md` |

Historically, installers and ad-hoc copies only wrote to `~/.claude/skills/`, leaving Antigravity (Neon/Gemini) and Codex agents completely blind to newly created skills (such as `thread-preview`).

**The permanent rule:** `<wolfepack>/skills/<name>/` is the **single canonical source of truth**, and [`scripts/sync-skills.py`](../../scripts/sync-skills.py) fans every validated skill out to **all** providers in one atomic step. Never hand-copy a skill to only `~/.claude/skills/`.

---

## Step-by-Step: Creating or Updating a Skill

### 1. Choose a kebab-case name & folder

Create `<wolfepack-path>/skills/<skill-name>/SKILL.md`:

- Folder name must be lowercase kebab-case (`^[a-z0-9]+(?:-[a-z0-9]+)*$`), e.g. `thread-preview`, `create-skill`, `delegate-worker`.
- Keep `SKILL.md` focused and concise (progressive disclosure). Put bulky references or helper scripts in optional sibling folders (`scripts/`, `references/`, `examples/`).

### 2. Write valid cross-provider YAML frontmatter

Every `SKILL.md` **must** start with UTF-8 (no BOM), LF line endings, and YAML frontmatter with `name` (exact match to folder) and a clear third-person `description` stating **what** the skill does and **when** to load it:

```markdown
---
name: my-skill-name
description: >-
  Short summary of what this skill does. Use whenever the user or workflow
  needs X, Y, or Z.
---
```

### 3. Use portable placeholders for repo scripts

Never hardcode a user-specific path inside canonical `skills/<name>/SKILL.md`. Use `<wolfepack-path>` (e.g., `python <wolfepack-path>/scripts/set-preview.py ...`) — `scripts/sync-skills.py` automatically substitutes the real local checkout path during install.

### 4. Decide whether the skill needs an always-on trigger pointer

Skills use **progressive disclosure** (only `name` + `description` are shown until activated). If agents should invoke a skill **proactively without being asked** (like `thread-preview` or `create-skill`):

1. Add a 1-2 line pointer in `CLAUDE.md` (and `agents/wolfe.md` / `agents/manager-brief.md` / `agents/worker-brief.md` if role-relevant).
2. Add the matching 1-2 line pointer in `templates/antigravity-plugin-AGENTS.md` (keep that file concise — Antigravity enforces a 24 KB per-file cap and 20k-token global rules budget).

### 5. Sync to ALL providers & verify zero drift

Run the cross-provider synchronizer and drift check:

```bash
python <wolfepack-path>/scripts/sync-skills.py
python <wolfepack-path>/scripts/sync-skills.py --check
```

Useful flags:
- `--dry-run`: preview what would be installed/updated without writing.
- `--skill <name>`: sync or check a single skill.
- `--targets claude,antigravity,codex`: target specific providers (default: `claude,antigravity`, plus `codex` automatically whenever `~/.codex` exists).
- `--all-targets`: include `codex` even before `~/.codex` exists.
- `--json`: emit machine-readable validation + sync status.

### 6. Run tests before committing

Verify skill frontmatter, sync behavior, and installers pass:

```bash
python -B -m unittest discover -s <wolfepack-path>/tests
```

---

## Troubleshooting: "An agent didn't see my new skill"

1. Run `python <wolfepack-path>/scripts/sync-skills.py --check`. If any target shows `missing` or `drifted`, run `python <wolfepack-path>/scripts/sync-skills.py`.
2. **Antigravity (`agy`):** Verify `~/.gemini/config/plugins/wolfepack/plugin.json` exists and that `~/.gemini/config/config.json` does **not** have `"wolfepack": {"enabled": false}` under `"plugins"`. Remember: an already-open conversation loads its skill index at session start — start a new turn/session or restart if you need a newly added plugin skill in the system prompt.
3. **Claude Code / CCR / Basalt / vLLM:** Verify `~/.claude/skills/<name>/SKILL.md` exists (and check `$CLAUDE_HOME` if overridden).
4. **Codex CLI:** Verify `~/.codex/skills/<name>/SKILL.md` exists.
5. **Frontmatter / encoding errors:** Windows PowerShell `Set-Content` writes a UTF-8 BOM + CRLF that breaks strict parsers. Always write `SKILL.md` in UTF-8 without BOM and LF line endings (`sync-skills.py --check` catches both automatically).
