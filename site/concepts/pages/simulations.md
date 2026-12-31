## At a Glance

**Simulations** (the What-If Fleet Playground inside `Command → Usage`) lets you forecast quota consumption, API cash spend, and weekly **Runway** *before* scaling your fleet up. Instead of waking up Thursday morning to a surprise `100%` quota wall, you test Beta concurrency, local GPU engine presets (**Quality Basalt** vs. **Performance vLLM**), and free local GPU offload ratios upfront and verify one decisive inequality: **`Days to 100% > Days to Reset`**.

## Mental Model & Story

Running a multi-provider AI studio mixes three completely different economic currencies:
1. **Flat-rate subscription quotas** (Claude Plan, Antigravity Plan, Codex Plan), measured in **`%` of a rolling or weekly window**—NOT dollars.
2. **Pay-as-you-go API spend** (OpenRouter Flash/DeepSeek/GLM spillover or direct API overage), measured in **real out-of-pocket cash (`$`)**.
3. **Owned local silicon** (RTX 5090 or Apple Silicon Mac Studio), running with **zero per-token API fees** up to your active engine preset's safe slot cap (`2B+1R` / `<= 4` on **Quality Basalt**, or `5–6` concurrent Pups on **Performance vLLM**).

Blending those three into one fake "estimated dollar total" confuses operators. WolfeDen keeps **Plan Usage (`%`)** strictly separate from **API-Only Cash (`$`)**, reserving hypothetical *API-equivalent value* (`~$XX API equiv`) strictly for ROI tooltips.

With Simulations, you ask concrete "what-if" questions before kicking off a heavy sprint: *"If I run 3 Betas instead of 2 and offload 75% of Pup turns to my local RTX 5090, does my frontier subscription comfortably survive until Monday's reset?"* If the answer turns amber or red, you adjust *before* burning the budget—by shifting more work to free local slots, lowering Beta WIP, or letting **Pack Failover** and **Low-Spend Mode** (with default-ON **Auto-switch to vLLM** coupling) catch you gracefully.

## Interactive Visual

[[CONCEPT_VISUAL]]

## How to Use It

1. **Open `Command → Usage → What-If Fleet Playground`** before starting a multi-day Initiative or scaling from 1 Beta to 3 Betas.
2. **Compare `Days to 100%` against `Days to Reset`.** Green means your current burn rate resets safely before exhaustion; amber/red means adjust WIP or local offload now.
3. **Configure your Pack Failover order** in `Settings → 3. Packs & Failover` (for example, `#1 Claude → #2 Neon → #3 Local/OpenRouter`) with a quota trigger (default `95%`) so work never stalls overnight.
4. **Tune Low-Spend & Engine Switching Guardrails** in `Settings → 6. Quota & Low-Spend`: keep **Auto-switch to vLLM in Low-Spend Mode** (`low_spend_auto_vllm`, default **ON**) enabled so Low-Spend automatically expands free local capacity to `5–6` vLLM Pups (falling back cleanly to Basalt if Docker is offline), and leave **Allow Den Lead Autonomous Engine Switching** (`allow_den_lead_engine_switch`, default **OFF**) off unless you want Tier-2 autonomous swaps instead of Human-approved `action-card` switches (`POST /api/fleet/engine-mode`).

## Rules of Thumb

- **Keep frontier models to ~10–15% of total tokens.** Offloading 70–85% of routine code, test, and review turns to free local GPUs or pennies-per-run Flash APIs cuts frontier burn up to **80%**.
- **Check Runway before doubling WIP.** Going from 2 to 4 concurrent Betas doubles frontier review load even if Pups are free—simulate the impact first.
- **Never mix subscription `%` with API `$`.** Track real cash separately from plan quota share so you always know your true out-of-pocket spend.
- **Let Low-Spend Mode + Auto-vLLM protect weekends.** When a plan quota nears its ceiling, Low-Spend parks Betas and automatically shifts your local GPU to **Performance (vLLM)** (`5–6` Pups with the `48k` context guardrail) so your Alpha keeps shipping with zero API fees and zero surprise overage—and restores **Quality (Basalt)** when Low-Spend exits.

## Related Concepts

Explore the **Quality (Basalt) vs. Performance (vLLM)** GPU tradeoff and `48k` context guardrail in [Performance](/docs/concepts/performance), see how Runway informs sustainable WIP in [Pack Sprint](/docs/concepts/pack-sprint), and learn how Alphas and Den Lead propose engine or stack changes safely via allowlisted action cards in [Permissions & Guardrails](/docs/concepts/permissions-guardrails).
