# Near-100% AI Swarm Uptime at Low Cost

Here is the #1 myth about running an AI engineering swarm: *"Sure, multiple agents sound cool, until you hit a weekly subscription wall on Wednesday or get a $500 API bill on Friday."*

If you run every agent on raw cloud API tokens from one provider, that myth is completely true. **WolfeDen** flips the math by treating AI compute like a **hybrid solar + battery + grid power system** for your home:

- **Your local GPU is your rooftop solar panel:** It generates free (`$0.00/token`) power all day with zero utility rate limits, absorbing the heavy, repetitive lifting.
- **Your flat-rate frontier subscriptions (Claude, Antigravity/Neon, Codex) are your high-voltage precision lines:** Reserved strictly for the moments where top-tier architectural judgment actually matters.
- **Automatic Pack Failover & budget cloud APIs (`qwen4` = `OpenRouter/qwen/qwen4-35b-a3b`, then DeepSeek / GLM — the `qwen4 -> deepseek -> glm` chain) are your automatic transfer switch and backup generator:** The instant one provider approaches its ceiling, power shifts smoothly to the next healthy lane — so your engineering swarm stays online **near 100% of the time** without manual babysitting.

![Near-100% AI Swarm Uptime at Low Cost](assets/uptime-cost-engine.svg)

---

## Why Naive Agent Setups Burn Money So Fast

Let's look at what happens in a typical multi-agent coding week when everything runs on one flagship cloud API:

```text
Weekly spend for heavy multi-agent coding (beyond a base subscription):

All-Flagship Cloud API       : ########################  ~$500 / week
WolfePack Budget Cloud Mix   : ##                        ~$15–45 / week
WolfePack + Local RTX 5090   : $0                        $0 / week (electricity only)
```

Three habits drain budgets unnecessarily:
1. **Using a VP's brain to do intern work:** Running a flagship model through 40 turns of reading files, tweaking tests, and re-running linters.
2. **Re-reading giant files over and over:** Reading an 18,500-line Python server file raw burns ~176,000+ tokens *in one read* — when an AST symbol index (`scripts/source-index.py`) shows every function and line number in ~6,700 tokens (**96.2% fewer tokens**).
3. **Cold-starting sessions & polling in loops:** Spinning up fresh processes drops your **Prompt Cache**, and polling *"are you done yet?"* burns turns for nothing.

WolfeDen attacks **every single one** of those leaks at the harness level.

---

## Our Real Setup: RTX 5090 + Qwen4 (`Basalt` + `vLLM`)

To show this isn't theoretical, here is the exact local hardware & model architecture we run every day to build WolfePack itself:

### 1. The Model: `Qwen4-35B-A3B` (Mixture-of-Experts)
- Think of a **Mixture-of-Experts (MoE)** model like a massive reference library where only the exact shelf needed for your current sentence gets pulled down.
- `Qwen4-35B-A3B` carries **35 billion parameters** of coding knowledge, yet only activates **~3.8 billion parameters per token** — giving you smart, high-precision coding edits at blazing speeds on a single consumer GPU (an NVIDIA RTX 5090 with 32 GB VRAM).

### 2. The Local Engines (Why We Retired Ollama)
We standardized our local stack on two purpose-built high-throughput servers (completely retiring Ollama/`local-qwen`):
- **Basalt (`127.0.0.1:8085`, `local-basalt`):** Our primary `$0` Pup workhorse (`scripts/start-basalt.ps1`). Runs `Qwen4-35B-A3B-NVFP4` natively on Blackwell (`sm_120`) with a **256k token context window** (`--kv int8`, expandable up to 1M with `nvfp4`), **4 concurrent slots** (`--max-running 4`), speculative drafting (`--drafter dflash2`), and native Anthropic `/v1/messages` + OpenAI `/v1/chat/completions` endpoints routed cleanly through **CCR (`:3456`)**.
- **vLLM (`127.0.0.1:8100`, `local-vllm`):** Fast **64k context** engine reserved for read-only **Scout** tasks and rapid repo exploration.

### 3. Real Measured Proof (Not Marketing Slides)
Here is an actual live 48-hour snapshot pulled directly from `scripts/retro-audit.py --since 48h --model local-basalt` while building real WolfePack features, tests, and Go CLI code:

| Metric (Live 48h `local-basalt` Cohort) | Measured Result | What It Means in Plain English |
| --- | --- | --- |
| **Total local Qwen4 Pup runs** | **63 runs** | Real production harness PRs & tests — not toy demos |
| **Actual money spent** | **`$0.00`** | Pure local GPU compute |
| **Cloud API spend avoided** | **`$231.53`** | What those exact tokens would have cost on cloud APIs in just 48 hours |
| **Crash / fatal error rate** | **`0.0%` (0 of 63)** | Zero crashes across 63 autonomous runs |
| **Median generation speed** | **`298.3 tok/s`** *(p90 `448.9`, peak `573.6`)* | Faster than most frontier cloud APIs — with zero rate limits |

And in our earlier **8-run Retro #01 baseline audit (~400 tool calls)**, local Qwen4 achieved **`99.75%` edit precision** (`399/400` `Edit` calls clean) — proving local Qwen4 wasn't sloppy; harness guardrails were what unlocked its accuracy.

> **The secret ingredient isn't just the GPU — it's the `/retro` flywheel.** When a local Pup hits friction (like a headless shell permission block or a too-tight turn cap), we don't panic and abandon local models. We run `/retro` (`scripts/retro-audit.py`), fix the harness guardrail once, and every future `$0` Pup gets smarter and faster forever. (Read the full war story in **[Blog 06: Teaching a $0 RTX 5090 Qwen4 to Punch Above Its Weight](Teaching-a-$0-RTX-5090-to-Punch-Above-Its-Weight)**.)

---

## Multi-Provider Pack Profiles: Mix and Match Every Role

WolfeDen separates every pack into **5 distinct slots** — `alpha`, `beta`, `pup`, `reviewer`, and `scout` — and ships with four built-in **Pack Profiles** (plus unlimited custom mixes):

| Pack Profile | Alpha | Beta | Pup | Reviewer | Scout | Default Failover |
| --- | --- | --- | --- | --- | --- | --- |
| **Wolfe · Claude** (`claude`) | `claude-opus` | `claude-sonnet` | `qwen4` *(fallback: `deepseek` / `glm`)* | `glm-pro` | `local-vllm` | `low_spend` |
| **Neon · Antigravity** (`neon`) | `antigravity-pro` *(Gemini 4 Neon)* | `antigravity-flash` *(or Pro)* | `antigravity-flash-lite` *(or `$0` `local-basalt`)* | `antigravity-pro` | `local-vllm` | `swap_codex` |
| **Hybrid Pack** (`hybrid`) | `claude-opus` | `antigravity-pro` | `qwen4` *(fallback: `deepseek` / `glm`)* | `glm-pro` | `local-vllm` | `low_spend` |
| **Codex · GPT** (`codex`) | `codex-gpt` *(GPT-6.2 Sol)* | `codex-mini` *(GPT-6 Luna)* | `codex-mini` | `codex-gpt` | `local-vllm` | `swap_neon` |

You can customize any slot per profile in **Settings → Pack Profiles**, and each **Project Pack** picks its own Model Stack independently (protected by Human CEO approval via **Model Stack Proposals** so no agent can secretly raise your spend).

---

## How the Pack Failover System Keeps Uptime Near 100%

Every major cloud subscription has weekly or rolling usage caps. Without failover, hitting 100% on one provider brings your entire team to a screeching halt.

WolfeDen's **Pack Failover & 3-Stage Routing Engine** (`packages/wolfeden/providers.py`) works like an automatic transfer switch:

```mermaid
flowchart TD
  S["Active Pack Running<br/>(e.g. Wolfe · Claude)"] --> Q{"Quota usage >= threshold?<br/>(default: 95%)"}
  Q -- "No" --> S
  Q -- "Yes" --> F{"Configured Failover Action"}
  F -- "Priority Pack Queue" --> N["Swap to next enabled pack<br/>(Claude -> Neon -> Codex)"]
  F -- "low_spend" --> L["Park Betas · Shift Pups to<br/>$0 local-basalt / qwen4 (OpenRouter) -> DeepSeek -> GLM"]
  F -- "handoff_and_stop" --> H["Write clean handoff brief<br/>& pause safely (zero runaway spend)"]
  F -- "continue_api" --> A["Fallback via OpenRouter<br/>closest_model_order -> local GPU"]
```

### Three Layers of Resilience
1. **Quota-Threshold Pack Failover (`DEFAULT_FAILOVER_POLICY`):**
   - Watches provider usage against a configurable ceiling (default **`95%`**, tunable `50–100%`).
   - Maintains a **priority-ordered queue** of enabled packs (`Claude` → `Neon` → `Codex`) so when your #1 subscription gets close to empty, WolfeDen hands off cleanly to your #2 pack before you ever hit a hard lockout.
   - If *every* subscription is exhausted, `exhaustion_action` chooses cleanly between **`handoff_and_stop`** (safe default — saves a handoff note and pauses with zero surprise billing) or **`continue_api`** (explicit opt-in to continue on pay-per-token API credits).
2. **3-Stage Execution Routing (`DEFAULT_ROUTING_POLICY`):**
   - **Native CLI unavailable?** Configurable (`confirm_openrouter`, `warn_and_openrouter`, or `block_api_fallback`) so you never accidentally spill onto paid API credits without knowing.
   - **OpenRouter hiccup?** Automatically walks `closest_model_order` — `qwen4` (`OpenRouter/qwen/qwen4-35b-a3b`, ~$0.02/1M in, $0.15/1M out) first, then **DeepSeek V4.1 Flash** (`deepseek`), **GLM-5.3 Flash / GLM-5.4** (`glm` / `glm-pro`), frontier OpenRouter models (Neon / Carbon / GPT-6.2 Sol), and local Basalt / local vLLM — or falls back straight to local GPU.
3. **Smart Pack Advisor (`howl setup --recommend`):**
   - Scans your actual GPU/VRAM, RAM, CPU cores, and running local servers (`:8085` / `:8100`), asks your coding volume (`light`, `medium`, `heavy`, `swarm`) and weekly budget, and recommends the exact 5-slot lineup that maximizes uptime for your wallet.

---

## Don't Have an RTX 5090 Yet? No Problem

Even on a laptop with zero local GPU, the exact same architecture saves 70–90%:
- **Run the exact same `Qwen4-35B-A3B` MoE model through OpenRouter** — no local GPU needed. The `qwen4` alias (`OpenRouter/qwen/qwen4-35b-a3b`, live pricing **~$0.02/1M input, $0.15/1M output**) is the **default cloud fallback Pup**, and it automatically falls through to **DeepSeek V4.1 Flash** (`deepseek`) or **GLM-5.3 Flash / GLM-5.4** (`glm` / `glm-pro`) if Qwen4 fails.
- Put your flat-rate **Claude** or **Antigravity (Neon)** subscription on the **Alpha** and **Beta** slots.
- Route **Pups** through **OpenRouter** along `qwen4 -> deepseek -> glm` (pennies per task), and **Reviewers** on **GLM-5.4 Pro**.
- Turn on **`source-index` + `codeexec`** and **Warm Prompt Caching** so every session reads 90%+ fewer tokens.

---

Next up: **[Conversations & Shift Handoffs](Conversations-and-Shift-Handoffs)** — how WolfeDen keeps long-running threads blazingly fast and crystal-clear without ever blowing out memory.
