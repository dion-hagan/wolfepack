# The Great De-Clauding

*By 🦊 Sara · Engineering Case Studies & Benchmarks · 6 min read*

![Mid-century modern editorial illustration of a sleek obsidian-and-amber locomotive engine surging out of a warm drafting studio beneath luminous teal orbital arcs, launching crisp sage-emerald and cream paper planes across the night sky while an unlabelled brass gauge rests calmly near zero](assets/blog-19-hero.jpg)

Anyone can slash their Claude bill to zero by simply shipping less software.

That is the sneaky flaw in most "we ditched frontier AI!" blog posts. They brag about moving off an expensive subscription, show a dramatic downward spend chart, and quietly forget to show two things: **what else they burned instead**, and **whether anything actually shipped to `main`**.

So when we started moving WolfePack's day-to-day workload off Claude, we held ourselves to a harder rule: **no hiding behind `$0*` footnotes, and no celebrating token counts without measuring shipped commits.** We track **Neon total usage (+ local RTX 5090 + OpenRouter) directly alongside Claude usage** — and we judge the switch by **landed commits and `main` landings per day**.

Here is what actually happened when we drove weekly Claude usage below **`<0.1%`** while speeding *up* by **`2.1×–3.5×`**.

---

## No `$0*` Footnotes: Where Every Token Actually Went

Let's put every engine on the table honestly — because "off Claude" does **not** mean "made of free magic":

- **Neon / Antigravity (`gemini` / `helium` spillover):** Real plan quota consumption on our Antigravity/Neon pool. We count **Neon total usage** directly alongside Claude usage instead of sweeping it into a `$0*` footnote. Moving heavy orchestration and Builder spillover onto Neon is what allowed **weekly Claude usage to drop under `<0.1%`** without stalling the studio.
- **Local RTX 5090 (`local-basalt`, `Qwen4-35B-A3B`):** Genuine **`$0.00` marginal API spend** (plus real hardware depreciation and electricity). In our Dec 16–20 retrospective alone, `local-basalt` delivered **`$857.28`** in avoided Claude-equivalent API spend — and passed **`6/6` (`100%`)** on our `coder-eval` suite at **`$0.00`** cost per pass (**`6.8s`** median in the `v1.2.0` baseline).
- **OpenRouter cloud specialists (`glm-pro`, `deepseek-v4-pro`, fallback routes):** Real **cash spend** — small, targeted, and reserved primarily for complex code reviews and overflow where a second model family adds real defect-catching signal.
- **Claude:** Dropped to **`<0.1%` weekly usage**, kept strictly as a surgical reserve rather than the studio's daily workhorse.

Even our own telemetry had to earn that honesty. During the Dec 16–20 retro audit, we caught a bug where our audit script fell back to Claude CLI's raw Anthropic-priced totals for OpenRouter runs — overstating actual OpenRouter cash spend by **~10–15×**. We fixed the pricing table instead of quoting fake savings.

## Velocity Check: Did We Actually Ship More?

Cutting Claude usage from 100% to `<0.1%` is only impressive if the factory speeds up *or* holds steady. When we compared our **actual landed commits and `main` landings** across regimes, the gap wasn't subtle:

![Dark editorial chart comparing WolfePack hybrid stack (Neon total usage plus RTX 5090 plus OpenRouter) against Claude Peak Week and 35-day active average across commits per day, main landings per day, and cost per commit](assets/blog-19-diagram.svg)

*Figure 1. Landed commits, `main` landings/day, and honest cost/commit comparing the WolfePack hybrid stack (Neon total usage + RTX 5090 + OpenRouter, `<0.1%` weekly Claude) against Claude Peak Week and the 35-day active average.*

| Regime | Commits / Day | `main` Landings / Day | Cost / Commit | Weekly Claude Share |
| --- | :---: | :---: | :---: | :---: |
| **Rolling 24h (WolfePack Stack)** | **112** | **58** | **`$2.62` cloud value · `$0.32` cash** | **`<0.1%`** |
| **5-Day Avg (WolfePack Stack)** | **73.2** | **57.0** | Hybrid (Neon + RTX 5090 + OR) | **`<0.1%`** |
| **Claude Peak Week** | 31.9 | 27.4 | `$13.17–$16.65` | Peak baseline |
| **35-Day Active Avg (Claude)** | 25.0 | — | `$18.40–$21.12` | Historical baseline |

That is not a vanity token-volume chart. **Shipped commit velocity jumped `2.1×–3.5×`** — from `25.0–31.9` commits/day on Claude to **`73.2`** over the 5-day average and **`112`** in the rolling 24-hour window, with **`57.0–58.0` real `main` landings/day** versus `27.4` during Claude Peak Week. Meanwhile, actual cash cost per commit dropped to **`$0.32`** (**`$2.62`** cloud value equivalent).

## Why the Hybrid Stack Won (and Where It Nearly Broke)

De-Clauding wasn't a blind model swap. Three practical engineering choices made the hybrid stack hold up under real production load:

1. **Match the silicon to the role:** `local-basalt` (`Qwen4-35B-A3B`) proved strong on targeted edits and reviews — **`69.7%`** Builder completion and **`76.9%`** Reviewer completion at concurrency **1–2**, running up to **`331.2 tok/s`** at concurrency 1. Crossing to 3–4 concurrent Builders cut completion nearly in half (**`37.5%`**), and hitting 5 slots triggered KV thrash (**`23.1%`** done, **`65.4 tok/s`**). Capping the queue at **2 Builders + 2 Reviewers** made local execution boring and dependable.
2. **Stop spilling monolith chaos onto Flash models:** When we looked at why cloud Flash Pups stalled during peak load (`22–27%` done; `0/14` on early `qwen4` OpenRouter spillover), it wasn't raw IQ — it was dumping 45k-line UI edits into an already-congested 13-agent fleet. Modularizing hot files, adding `source-index`, and routing overflow cleanly to Neon (`helium`) flipped the curve.
3. **Keep reviews mandatory and model-diverse:** Pairing local `$0` Builders with dedicated Reviewers (`local-basalt` at low concurrency plus `glm-pro` and `deepseek-v4-pro`, which hit **`57.8%`** and **`100%`** Reviewer completion with **`0.0%`** errors) drove pre-merge catches up so higher velocity didn't turn into a regression pileup.

## What We Still Keep Honest

Moving **Neon total usage (+ RTX 5090 + OpenRouter)** to carry nearly the entire load — and holding **Claude below `<0.1%` weekly** — isn't a dogma against Claude. Frontier Claude remains genuinely great for rare, gnarly architectural calls when you actually need it. And our Neon/Antigravity plan quota, local GPU hardware, and `$0.32`/commit OpenRouter cash spend are **all real costs** that belong right next to the Claude baseline, never buried in fine print.

The real win of **The Great De-Clauding** isn't ideological — it's leverage. When you stop treating one frontier subscription as your only hammer, measure **landed commits instead of vibes**, and respect your hardware's concurrency cliffs, you can keep **`<0.1%`** weekly Claude usage **and** ship **`2.1×–3.5×`** faster.

---

[← Previous: How to Think About Your Local System for AI Agents](How-to-Think-About-Your-Local-System-for-AI-Agents) · [Engineering Blog Index](Blog) · [Next: The Pack That Optimized Itself: Hybrid Delegation →](The-Pack-That-Optimized-Itself-Hybrid-Delegation)
