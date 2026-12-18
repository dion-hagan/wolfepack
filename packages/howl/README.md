# howl

> Cozy, colorful, cross-platform CLI for **WolfePack**, **packrun Pups**, and **WolfeDen**.  
> Built in Go with [Cobra](https://github.com/spf13/cobra) and [Charm Lipgloss](https://github.com/charmbracelet/lipgloss) — one pre-compiled binary for **Linux**, **macOS**, and **Windows** (`CGO_ENABLED=0`).

## Why `howl`?

Historically, WolfePack relied on separate PowerShell (`packrun.ps1`, `install.ps1`, `start-wolfeden.ps1`), Bash (`setup.sh`, `install.sh`), and Python (`setup.py`, `scripts/update.py`) entrypoints. **`howl`** brings all of them into one warm, zero-runtime executable that works identically on bash, zsh, PowerShell, and CMD — while keeping the legacy scripts around as fallbacks.

## Commands

| Command | Purpose |
| --- | --- |
| `howl` | Warm cozy wolf banner + quick command guide |
| `howl run` | Dispatch a bounded Pup task (`deepseek`, `glm`, `glm-pro`, `local-vllm`, `local-qwen`, `codex-gpt`, `antigravity-pro`, etc.), stream live NDJSON logs for WolfeDen, and enforce Low-Spend & Maintenance guardrails |
| `howl setup` | Cozy interactive setup wizard (or `--agent` structured JSON mode, `--demo`, `--check`, `--recommend`) |
| `howl install` | SHA-256 safe installer for `CLAUDE.md`, `skills/*`, `wolfepack.config.yaml` (never overwritten), and the `howl` binary itself |
| `howl den [start\|open\|stop\|status]` | Manage the local WolfeDen web UI (`http://127.0.0.1:4100`) and Edge/Chrome app window |
| `howl doctor [--json]` | Inspect OS/CPU/GPU/VRAM hardware, installed tools (`git`, `gh`, `claude`, `ccr`, `ollama`), and live ports (`:4100`, `:3456`, `:8100`, `:11434`) |
| `howl update [--channel stable\|beta\|latest] [--apply]` | Check or safely apply SemVer updates and re-sync installed skills |
| `howl glossary` | Print plain-English Jargon Decoder cards |
| `howl version [--json]` | Show version, git commit, build date, OS, and arch |
| `howl completion <bash\|zsh\|fish\|powershell>` | Generate shell autocompletion |

## Examples for Humans & AI Agents

```bash
# Check workstation readiness (human cozy table or JSON for agents)
howl doctor
howl doctor --json

# Run agent-native setup (returns structured JSON; exit 0 = ready, 2 = waiting on user)
howl setup --agent --default-provider claude --default-cwd ~/code

# Dispatch a cloud Pup via OpenRouter/CCR (works identically on Linux, macOS, Windows)
howl run \
  --model glm \
  --cwd /path/to/worktree \
  --permission-mode acceptEdits \
  --label "Add parser unit tests" \
  --parent "<alpha-session-id>" \
  --role pup \
  --max-turns 30 \
  --task-file /tmp/pup-brief.md

# Dispatch a read-only $0 local GPU exploration Pup via vLLM Qwen4
howl run \
  --model local-vllm \
  --cwd /path/to/worktree \
  --permission-mode plan \
  --label "Locate auth call sites" \
  --task-file /tmp/explore-brief.md

# Open WolfeDen dashboard in app mode
howl den open
```

## Building & Cross-Compiling

```bash
# Windows (builds local binary, installs to %LOCALAPPDATA%\wolfepack\bin, builds all 6 targets)
.\scripts\build-howl.ps1

# macOS / Linux (builds native binary + all 6 cross-platform binaries into dist/howl/)
./scripts/build-howl.sh
```

Release binaries for `windows/amd64`, `windows/arm64`, `darwin/arm64`, `darwin/amd64`, `linux/amd64`, and `linux/arm64` are attached to GitHub Releases (`v*` tags) via `.github/workflows/release-howl.yml`.
