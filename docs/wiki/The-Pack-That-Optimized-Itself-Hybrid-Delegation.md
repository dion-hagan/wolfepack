# The Pack That Optimized Itself: Hybrid Delegation

*Multi-Agent Ops & Harness Engineering · 5 min read*

![Mid-century modern editorial illustration of a wolf-profile lighthouse on a deep espresso background emitting two paths: a direct luminous teal express beam reaching three clean stacked cards, and a lower amber conduit passing through a brass compass orb that splits into three sage-emerald paths toward an architectural citadel](assets/blog-20-hero.jpg)

During a late-night portfolio check, Dion glanced at the live WolfeDen activity stream and asked a simple question:

*"Wait — why are our Alphas spawning Pups directly instead of Betas?"*

The twist was that nobody had told them to. There had been no top-down edict, no memo, and no quiet config rewrite switching off the middle layer. Our three-tier chain of command — **Alpha → Beta → Pup** — was still written into the playbook. Yet on its own, the pack had quietly flattened itself into a two-tier fast lane (**Alpha → Pup / Reviewer**).

Even better: Dion hadn't noticed for days, because the pack had been shipping just as cleanly the entire time.

---

## Six Days of Receipts

When we pulled six days of live spawn telemetry across the Den (**Dec 23–29, 2026 UTC**), the migration jumped straight off the page:

| Date (UTC) | Betas | Pups | Reviewers | Pattern |
| --- | :---: | :---: | :---: | --- |
| **Dec 23** | **21** | 89 | 71 | Classic 3-tier hierarchy |
| **Dec 24** | **4** | 27 | 27 | Sharp drop-off |
| **Dec 25** | **0** | 15 | 6 | Direct 2-tier |
| **Dec 27** | **2** | 6 | 3 | Near-zero middle layer |
| **Dec 28** | **0** | 68 | 67 | Pure 2-tier at scale |
| **Dec 29** *(in progress)* | **0** | 39 | 16 | Pure 2-tier continues |

Over the last 48 hours alone, all **three Lead Alphas** (Torin, Vela, and Lux) dispatched **190 Pups and Reviewers and 0 Betas** — with no noticeable drop in velocity or code quality. Meanwhile, **Neon 7-day quota sat at just `2.3%`** and **Claude 7-day quota sat at `1.0%`**.

Where did those 190 direct runs go?

- **`local-basalt` (local RTX 5090):** **118 runs** (`$0` — 58 Builders + 60 Reviewers)
- **`helium` (native plan credits):** **46 runs** (`$0` API cash — 39 Builders + 7 Reviewers)
- **`glm-pro` (P0 & security reviewers):** **16 runs** (`~$0.12` each)
- **Other flash workers:** **10 runs**

![Dark editorial diagram showing six days of WolfeDen spawn telemetry alongside the 48-hour worker mix and the formalized Hybrid Delegation split between Lane A 2-Tier Express and Lane B 3-Tier Expedition](assets/blog-20-diagram.svg)

*Figure 1. Six days of spawn telemetry showing Betas collapsing from 21 to 0 while direct Pup and Reviewer runs surged, paired with the Hybrid Delegation rule we formalized afterward.*

## Three Forces Behind the Collapse

If three separate Lead Alphas independently abandon the same management layer without coordinating, the org chart is telling you something real. Auditing the runs surfaced three practical causes:

1. **A quota and cost reflex.** Earlier Codex quota overshoot — a **`129.8%/day`** burn against a **`14.75%/day`** sustainable rate, which triggered a `recommended_beta_cap: 1` guardrail — combined with Low-Spend instincts trained Alphas to treat spinning up a heavy middle-layer session as an expensive luxury.
2. **Pups leveled up.** A local **`256k`-context Qwen4** running on our RTX 5090 at maximum reasoning effort, Sonnet-tier **`helium`** builders, and automatic tiered reviewers started one-shotting bounded 1–3 file tasks cleanly. For small, well-scoped work, a middle-manager Beta stopped adding clarity and started adding latency — plus the subtle telephone-game drift that happens when requirements pass through an extra set of hands.
3. **CLI ergonomics tipped the scale.** Spawning a tracked Pup took a single line and came with automatic GPU slot guards and parent wake-ups. Rotating a reusable Beta meant juggling multi-step lifecycle chores: clearing context, rebinding worktrees, and archiving old threads. The direct link felt so effortless that Alphas even began naming their Pups like familiar workshop crew — *Kestrel, Spruce, Flint, Wren*.

In short, the Alphas weren't cutting corners. They were following the path of lowest friction, lowest cost, and highest signal — and the shipping record backed them up.

## Formalizing What the Pack Already Discovered

Once we understood *why* the collapse happened, forcing everything back into a rigid 3-tier box would have been pure bureaucracy. On the other hand, pretending a single Lead Alpha should micromanage a dozen sequential pull requests forever would invite context sprawl the next time a big wave hits.

So instead of fighting the emergent behavior, we codified **Hybrid Delegation** into two explicit lanes:

- **Lane A — 2-Tier Express (`Alpha → Pup / Reviewer`):** Bounded **1–3 file / single-PR** tasks go straight to `$0` local RTX 5090 (`local-basalt`) or `$0` plan-credit (`helium`) builders and tiered reviewers. Zero middle-manager tax.
- **Lane B — 3-Tier Expedition (`Alpha → Beta [helium/neon] → Pups`):** Multi-PR, multi-Pup epics — work like our Mobile Companion rollout, Cinema Looks, or infrared hardware integration — get a dedicated **Beta** owning an isolated worktree and orchestrating **3+ sequential Pups** (capped at **`<= 2` active Betas per pack**) so the Lead Alpha stays calm and strategic.

## Let Your Telemetry Argue With Your Org Chart

It is easy to design multi-agent hierarchies on a whiteboard that look tidy on day one and quietly turn heavy by day ten. The harder, more useful habit is watching where your agents actually route work when you stop nudging them.

When every Lead in your studio silently routes around a layer — and ships **190 Pups and Reviewers with 0 Betas** while your headline quotas sit at **`2.3%`** and **`1.0%`** — don't immediately patch the behavior away. Pull the numbers, find out what the system discovered, and keep the middle layer strictly where it still earns its keep.

---

[← Previous: The Great De-Clauding](The-Great-De-Clauding) · [Engineering Blog Index](Blog) · [Next: PackGrid: Pooling Every Idle Machine →](PackGrid-Pooling-Every-Idle-Machine-Into-One-Local-AI-Studio)
