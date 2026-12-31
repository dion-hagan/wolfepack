## At a Glance

**Performance** is WolfeDen's real-time hardware and inference telemetry lens—tracking generation speed (**`tok/s`**), **Prompt Cache Hit %**, **Prefill vs. Decode latency**, local GPU **KV-Cache Pressure**, and your active **Local GPU Engine Preset**. On a 32 GB RTX 5090, WolfeDen lets you switch cleanly between two mutually exclusive presets: **Quality (Basalt)** (`256k` context, recommended **`2B+1R`** / safe hard cap **`<= 4`** slots) for deep context, and **Performance (vLLM)** (`64k` context, continuous batching at `--max-num-seqs 8`, **`5–6` concurrent Pups** / `5B+2R`) for high-throughput parallel batches.

## Mental Model & Story

Think of your GPU's **VRAM** (dedicated graphics memory) like a chef's prep counter. First, the model weights themselves take up a fixed slice of the counter (made compact through **quantization** like `NVFP4` and **Mixture-of-Experts** architectures like `Qwen4-35B-A3B` that activate only 3B parameters per token). The remaining space holds the **KV Cache**—the short-term working memory storing every token already read by active conversations so the GPU does not have to re-read files from scratch on every new word.

When you run **Quality (Basalt)** on `:8085`, you get a massive **`256k` context window** with up to **4 local Pups** (`2B / 1R` recommended, `2B / 2R` safe ceiling) generating smoothly at **45–85 `tok/s`**. Pile 6–7 Pups onto Basalt and they run out of counter space and start knocking each other's bowls onto the floor (**KV Thrash**), forcing painful full-prompt **Prefill** re-reads.

When you need **5–6 parallel local Pups** instead of 256k context—for example during a heavy backlog sprint or Low-Spend Mode—flip the Cockpit segmented toggle to **Performance (vLLM)** on `:8100`. WolfeDen's **Graceful Engine Swap Orchestrator** (`/api/fleet/engine-mode`) acquires an exclusive `swap_hold` lock, drains active local Pups, frees >= 26–28 GiB VRAM, boots `packrun-vllm` with continuous batching (`--max-num-seqs 8`), and enforces a **`48k` Context Guardrail** so oversized tasks escalate cleanly instead of crashing into vLLM's `64k` ceiling.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Open `Command → Usage` or `Tasks & Beads Cockpit`** to view live `tok/s`, `Cache Hit %`, active local slot occupancy, and the segmented **Quality (Basalt) | Performance (vLLM)** toggle with its live transition badge (`Draining → ...` / `Swapping → ...`).
2. **Watch for the `KV Thrash Risk` badge** before raising Basalt slot caps—stay within `<= 4` slots on Basalt, or swap cleanly to **Performance (vLLM)** when you need `5–6` concurrent local Pups on bounded (`<= 48k`) tasks.
3. **Use tiered Reviewer routing (`--review-tier auto`).** Routine diffs (`<= 3` files, `<= 250` LOC, non-security) run on free local Reviewers when a reviewer slot is open, while deep/security/P0–P1 diffs route to a frontier/cloud Reviewer.
4. **Keep prefill tiny with `source-index` and `codeexec`.** Reading a 60-line symbol index instead of a 40,000-line file shrinks prefill latency, avoids KV-cache bloat, and keeps vLLM Pups comfortably below the `48k` guardrail.

## Rules of Thumb

- **Default to Quality (Basalt) (`2B+1R`, safe `<= 4`)** for everyday sprints and deep multi-file context (`256k`); switch to **Performance (vLLM)** (`5–6` Pups, `64k`) for wide, bounded parallel queues and Low-Spend bursts.
- **Never dual-load Basalt and vLLM.** Always swap through the Cockpit toggle or allowlisted `action-card` (`POST /api/fleet/engine-mode`) so `swap_hold` drains in-flight Pups and verifies VRAM before booting the target engine.
- **Target `40–60+ tok/s` for interactive Alphas, `25–50 tok/s` for background Pups.** Speed feels effortless in those bands; anything dropping below `15 tok/s` is a red flag for KV thrash or CPU offload.
- **Aim for `70–95%` Prompt Cache Hit % on warm threads.** High cache hits slash both time-to-first-token (TTFT) and cloud spend by 5–10×.
- **Spill overflow to cloud Flash, never starve the GPU.** Queuing or spilling overflow Pups along `helium → qwen4 → deepseek → glm` protects local workers with zero API fees.

## Related Concepts

Model how **Low-Spend Auto-vLLM Coupling** and local GPU offload protect your weekly cloud subscription in [Simulations](/docs/concepts/simulations), review Tier-3 vs. opt-in Tier-2 Den Lead engine switching in [Permissions & Guardrails](/docs/concepts/permissions-guardrails), see how fast workers run in [Pup](/docs/concepts/pup), and learn how concurrency caps shape [Pack Sprint](/docs/concepts/pack-sprint).
