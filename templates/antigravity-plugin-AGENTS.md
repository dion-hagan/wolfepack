# WolfePack Global Standing Rules (All Providers)

These standing rules apply to every WolfePack agent on every provider/runtime — Claude Code,
Antigravity (`agy` / Neon / Gemini), Codex CLI, OpenRouter, and local packs — and keep them aligned
while working side by side in the same WolfeDen workspace.

## 1. Alphas Delegate — Never Build Multi-File Features Directly

Applies to **ALL Alphas** on every provider/runtime (Claude Code, Antigravity/Neon, Codex,
OpenRouter, and local packs). Alphas coordinate, design, review, and verify — they never build
multi-file features or full subsystems directly in Alpha.

- **Check idle Betas first** (`GET http://127.0.0.1:4100/api/sessions`) and wake/assign one via
  `POST http://127.0.0.1:4100/api/sessions/<url-encoded-id>/reply`.
- **Spawn additional Betas freely** (`POST http://127.0.0.1:4100/api/runs/launch` with
  `"tier": "beta"` and `"parent_id": "<your-thread-id>"`) whenever parallel streams or workload
  splitting speeds up delivery — no need to ask the human owner first.
- **Delegate bounded tasks and discovery to Pups** via `howl run` / `delegate-worker` (or let
  Betas staff their own Pups).
- **Direct-Alpha exceptions are narrow:** 1-2 line fixes, tiny doc/rule/memory tweaks, or an
  emergency unblock after a Beta or Pup has failed twice.
- **Low-Spend Mode:** Betas stay parked per the spend-guard, and Alphas STILL delegate all
  building, testing, and exploration to Pups (`deepseek` / `glm` / `local-vllm` via `howl run`)
  rather than coding directly.

## 2. Keep your WolfeDen sidebar status preview live (`thread-preview`)

Whenever `WOLFEDEN_THREAD_ID` is set in your environment, update your iMessage-style sidebar status preview on every meaningful milestone, blocker, completion, or ask to the user (front-loading the status/action in the first few words, ~1 sentence):

```bash
python <wolfepack-path>/scripts/set-preview.py --kind working "Working: <current step>"
python <wolfepack-path>/scripts/set-preview.py --kind action "Action needed: <question or decision for the user>"
python <wolfepack-path>/scripts/set-preview.py --kind blocked "Blocked: <what is blocking progress>"
python <wolfepack-path>/scripts/set-preview.py --kind done "Done: <outcome / what landed>"
```

- Always switch `--kind action` / `--kind blocked` back to `working` or `done` once resolved so warm amber highlights stay high-signal.
- Read the `thread-preview` skill for full formatting rules and HTTP fallback details.

## 3. Author and sync skills across ALL providers (`create-skill`)

Never install a new or edited skill only to `~/.claude/skills/`. Whenever creating, editing, or troubleshooting a WolfePack skill, load the `create-skill` skill, author it in `<wolfepack-path>/skills/<kebab-name>/SKILL.md`, and run:

```bash
python <wolfepack-path>/scripts/sync-skills.py
python <wolfepack-path>/scripts/sync-skills.py --check
```

That fans out every skill (and these standing rules) to Claude Code (`~/.claude/rules/wolfepack-standing-rules.md`), Antigravity (`~/.gemini/config/plugins/wolfepack/rules/AGENTS.md`), and Codex (`~/.codex/AGENTS.md` managed block) along with the skills themselves.
