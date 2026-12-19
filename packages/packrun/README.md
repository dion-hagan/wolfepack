![packrun — Hybrid Pup Harness](assets/packrun-cover.jpg)

# packrun

The Pup harness for **WolfePack**. Dispatches bounded coding, testing, refactoring, and research tasks to low-cost OpenRouter models (**DeepSeek-V4.1-Flash**, **GLM-5.3-Flash**, **GLM-5.4**, **Codex**, **Gemini**) and local GPU models (**Qwen4-35B-A3B** via Basalt or vLLM) while keeping your main Claude Pro/Max subscription dedicated to **Alpha (`Wolfe`)**.

Every run streams `--output-format stream-json --verbose` events into `packages/packrun/runs/` so **WolfeDen** (`packages/wolfeden/`) can display the live thread and let you reply directly via `--resume`.

> **Preferred cross-platform runner:** Use [`howl run`](../howl/README.md) on **Linux, macOS, and Windows**. `packrun.ps1` remains here as the PowerShell fallback.

## Usage (`howl run` — Cross-Platform)

```bash
# Default Pup builder (DeepSeek-V4.1-Flash via OpenRouter/CCR)
howl run \
  --model deepseek --permission-mode acceptEdits --label "Add parser tests" \
  --cwd /path/to/my-repo --task-file /tmp/brief.md

# Senior Pup (GLM-5.4 via OpenRouter/CCR)
howl run \
  --model glm-pro --permission-mode acceptEdits --label "Refactor auth store" \
  --cwd /path/to/my-repo --task-file /tmp/brief.md

# Zero-cost local GPU Pup (Basalt on :8085 — always with --effort max)
howl run \
  --model local-basalt --effort max --permission-mode plan --label "Explore repo" \
  --cwd /path/to/my-repo --task "Summarize the architecture."

# Local fallback (vLLM on :8100) when Basalt isn't running
howl run \
  --model local-vllm --permission-mode plan --label "Summarize config" \
  --cwd /path/to/my-repo --task "Summarize the configuration flow."
```

## Legacy PowerShell Fallback (`packrun.ps1`)

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
  -Model deepseek -PermissionMode acceptEdits -Label "Add parser tests" `
  -Cwd C:\code\my-repo -TaskFile "$env:TEMP\brief.md"
```

## Files

- [`../howl`](../howl/) — Cross-platform Go CLI (`howl run`) powering Linux, macOS, and Windows Pup execution.
- `packrun.ps1` — PowerShell Pup dispatcher fallback (`-Model`, `-Task` / `-TaskFile`, `-Cwd`, `-PermissionMode`, `-Label`, `-RunId`, `-ResumeSessionId`, `-Role alpha|beta|pup|reviewer`, `-MaxTurns`, `-AllowedTools`).
- [`../../scripts/start-basalt.ps1`](../../scripts/start-basalt.ps1) — Launches Basalt serving `Qwen4-35B-A3B-NVFP4` on `http://127.0.0.1:8085` with 256k context, int8 KV cache, and parallel Pup slots.
- `docker-compose.vllm.yml` & `start-vllm.ps1` — Runs `nvidia/Qwen4-35B-A3B-NVFP4` via vLLM on `http://127.0.0.1:8100/v1` with 64k context (`65536` tokens) and continuous batching.
- `prompts/smoke-test-orchestrator.md` — Controlled smoke-test prompt for Wolfe.
