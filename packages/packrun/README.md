![packrun — Hybrid Pup Harness](assets/packrun-cover.jpg)

# packrun

The Pup harness for **WolfePack**. Dispatches bounded coding, testing, refactoring, and research tasks to low-cost OpenRouter models (**DeepSeek-V4.1-Flash**, **GLM-5.3-Flash**, **GLM-5.4**) and local GPU models (**Qwen4-35B-A3B** via Ollama or vLLM) while keeping your main Claude Pro/Max subscription dedicated to **Alpha (`Wolfe`)**.

Every run streams `--output-format stream-json --verbose` events into `packages/packrun/runs/` so **WolfeDen** (`packages/wolfeden/`) can display the live thread and let you reply directly via `--resume`.

## Usage

```powershell
# Default Pup builder (DeepSeek-V4.1-Flash via OpenRouter/CCR)
powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
  -Model deepseek -PermissionMode acceptEdits -Label "Add parser tests" `
  -Cwd C:\code\my-repo -TaskFile "$env:TEMP\brief.md"

# Senior Pup (GLM-5.4 via OpenRouter/CCR)
powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
  -Model glm-pro -PermissionMode acceptEdits -Label "Refactor auth store" `
  -Cwd C:\code\my-repo -TaskFile "$env:TEMP\brief.md"

# Zero-cost local GPU Pup (Ollama or vLLM)
powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
  -Model local-vllm -PermissionMode plan -Label "Explore repo" `
  -Cwd C:\code\my-repo -Task "Summarize the architecture."

powershell -NoProfile -ExecutionPolicy Bypass -File .\packrun.ps1 `
  -Model local-qwen -PermissionMode plan -Label "Summarize config" `
  -Cwd C:\code\my-repo -Task "Summarize the configuration flow."
```

## Files

- `packrun.ps1` — Main Pup dispatcher (`-Model`, `-Task` / `-TaskFile`, `-Cwd`, `-PermissionMode`, `-Label`, `-RunId`, `-ResumeSessionId`, `-Role alpha|beta|pup|reviewer`, `-MaxTurns`, `-AllowedTools`).
- `start-ollama-64k.ps1` — Sets 64k context, Flash Attention, and `q8_0` KV cache for Ollama on 32 GB GPUs.
- `docker-compose.vllm.yml` & `start-vllm.ps1` — Runs `nvidia/Qwen4-35B-A3B-NVFP4` via vLLM on `http://127.0.0.1:8100/v1` with 64k context (`65536` tokens) and continuous batching.
- `prompts/smoke-test-orchestrator.md` — Controlled smoke-test prompt for Wolfe.
