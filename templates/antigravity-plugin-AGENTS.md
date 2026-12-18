# WolfePack Global Standing Rules (Antigravity / Neon)

These lightweight standing rules keep Antigravity (`agy` / Neon / Gemini) agents aligned with Claude Code and Codex agents running in the same WolfeDen workspace.

## 1. Keep your WolfeDen sidebar status preview live (`thread-preview`)

Whenever `WOLFEDEN_THREAD_ID` is set in your environment, update your iMessage-style sidebar status preview on every meaningful milestone, blocker, completion, or ask to the user (front-loading the status/action in the first few words, ~1 sentence):

```bash
python <wolfepack-path>/scripts/set-preview.py --kind working "Working: <current step>"
python <wolfepack-path>/scripts/set-preview.py --kind action "Action needed: <question or decision for the user>"
python <wolfepack-path>/scripts/set-preview.py --kind blocked "Blocked: <what is blocking progress>"
python <wolfepack-path>/scripts/set-preview.py --kind done "Done: <outcome / what landed>"
```

- Always switch `--kind action` / `--kind blocked` back to `working` or `done` once resolved so warm amber highlights stay high-signal.
- Read the `thread-preview` skill for full formatting rules and HTTP fallback details.

## 2. Author and sync skills across ALL providers (`create-skill`)

Never install a new or edited skill only to `~/.claude/skills/`. Whenever creating, editing, or troubleshooting a WolfePack skill, load the `create-skill` skill, author it in `<wolfepack-path>/skills/<kebab-name>/SKILL.md`, and run:

```bash
python <wolfepack-path>/scripts/sync-skills.py
python <wolfepack-path>/scripts/sync-skills.py --check
```

That fans out every skill (and these rules) to Claude Code (`~/.claude/skills/`), Antigravity (`~/.gemini/config/plugins/wolfepack/`), and Codex (`~/.codex/skills/`) in one step.
