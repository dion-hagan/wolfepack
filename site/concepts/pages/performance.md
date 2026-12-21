## At a Glance

**Performance** is WolfeDen's real-time hardware and inference telemetry lens—tracking generation speed (**`tok/s`**), **Prompt Cache Hit %**, **Prefill vs. Decode latency**, and local GPU **KV-Cache Pressure**. Its central operational lesson is simple: on a 32 GB RTX 5090 running local Basalt workers, capping concurrency at **4 slots (`2B / 2R`: 2 Builders + 2 Reviewers)** keeps every worker blazing fast at `$0`, while pushing to 5–8 slots triggers **KV Thrash** that collapses speed across the whole card.

## Mental Model & Story

Think of your GPU's **VRAM** (dedicated graphics memory) like a chef's prep counter. First, the model weights themselves take up a fixed slice of the counter (made compact through **quantization** like `NVFP4` and **Mixture-of-Experts** architectures like `Qwen4-35B-A3B` that activate only 3B parameters per token). The remaining space holds the **KV Cache**—the short-term working memory storing every token already read by active conversations so the GPU does not have to re-read files from scratch on every new word.

When you run 1 to 4 local Pups simultaneously, each Pup gets a comfortable slice of the KV-cache counter and generates code smoothly at **45–85 `tok/s`**. Now watch what happens when you naively pile on 6 or 7 local Pups at once: they run out of counter space and start knocking each other's bowls onto the floor (**KV Thrash**). Every eviction forces the GPU to stop generating (**Decode**) and painfully re-read entire prompts from scratch (**Prefill**). Ironically, running 7 local Pups often finishes *slower* in total work per hour than running 4 cleanly—and feels frozen to every waiting Beta!

WolfeDen prevents that cliff structurally with the **2B / 2R Split**: reserving up to **2 local Basalt slots for Builders** and **2 for Reviewers** (hard combined cap `<= 4`), eliminating contention between building and reviewing while spilling overflow tasks cleanly to low-cost cloud Flash APIs.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Open `Command → Usage`** to view live `tok/s`, `Cache Hit %`, and active local Basalt slot occupancy per model.
2. **Watch for the `KV Thrash Risk` badge** before raising local slot caps—never force `> 4` concurrent local Pups on a 32 GB GPU without expecting severe latency cliffs.
3. **Use tiered Reviewer routing (`--review-tier auto`).** Routine diffs (`<= 3` files, `<= 250` LOC, non-security) run on `$0` local Basalt Reviewers when a reviewer slot is open, while deep/security/P0–P1 diffs route to a frontier/cloud Reviewer.
4. **Keep prefill tiny with `source-index` and `codeexec`.** Reading a 60-line symbol index instead of a 40,000-line file shrinks prefill latency and prevents KV-cache bloat.

## Rules of Thumb

- **Respect the 4-slot local ceiling (`2B / 2R`).** Two Builders + two Reviewers on a 32 GB RTX 5090 yields zero GPU contention and maximum verified work per hour; use `2B / 1R` when running extra-large context windows.
- **Target `40–60+ tok/s` for interactive Alphas, `25–50 tok/s` for background Pups.** Speed feels effortless in those bands; anything dropping below `15 tok/s` is a red flag for KV thrash or CPU offload.
- **Aim for `70–95%` Prompt Cache Hit % on warm threads.** High cache hits slash both time-to-first-token (TTFT) and cloud spend by 5–10×.
- **Spill overflow to cloud Flash, never starve the GPU.** Queuing or spilling Pup #5 to OpenRouter Flash costs pennies while protecting Pups #1–#4 at `$0`.

## Related Concepts

Test how local GPU offload protects your weekly cloud subscription in [Simulations](/docs/concepts/simulations), see how fast workers run in [Pup](/docs/concepts/pup), and learn how concurrency caps shape [Pack Sprint](/docs/concepts/pack-sprint).
