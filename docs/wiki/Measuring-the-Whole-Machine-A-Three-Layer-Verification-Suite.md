*By 🦊 Sara · Verification & Harness Engineering · 5 min read*

![Editorial cutaway illustration of a three-story mid-century architectural testing pavilion at night: an amber wind-tunnel with twin balance beams on the ground floor, goggled wolf pups coordinating blueprints along teal catwalks on the second floor, and a spectacled amber fox with brass calipers beside a glowing prism in the sage observatory above](assets/blog-15-hero.jpg)

A week ago, our release dashboard looked suspiciously cheerful. Our fast local track (`CoderEval`) had cleared **6/6 (`100%`)** at **`$0.00`** on a single RTX 5090, and a five-task Terminal-Bench 2.1 slice had just come back **`5/5` (`100%`)** with zero crashes and **`98.7%`** prompt caching.

Then Dion asked the uncomfortable question every honest systems engineer eventually asks: *"Great — one agent can fix a file in a box. How do we know the whole pack actually makes models better, safer, and cheaper instead of just busier?"*

He had put his finger straight on our blind spot.

Testing an autonomous coding studio with single-agent benchmarks is like bolting an engine to a garage dyno, cheering at the horsepower curve, and never checking the steering, the brakes, or whether the crew drops wrenches on the track. Even our first Terminal-Bench 2.1 run had a quiet shortcut: it drove Harbor's stock CLI with a pasted WolfePack prompt against one local GPU. It bypassed our real `howl` runner, skipped multi-agent delegation, and never tested whether a frontier cloud model gained anything from our harness at all.

So we built a **Three-Layer Whole-Harness Verification Suite** — one unified CLI (`scripts/benchmark.py --suite whole-harness`) grading model lift, multi-agent choreography, and security guardrails together, backed by over 200 hermetic verification tests.

## Three Floors Under One Roof

Instead of compressing everything into one opaque pass/fail badge, we split verification into three layers that answer three distinct engineering questions:

![The Three-Layer Whole-Harness Verification Suite diagram showing Layer 1 Harbor 0.30.0 and multi-model A/B lift, Layer 2 five-scenario multi-agent pack orchestration on an ephemeral server, and Layer 3 nine zero-token security guardrail and skill efficiency probes feeding into the unified Rule 7 clean-room and regression gate](assets/blog-15-diagram.svg)

*Figure 1. Each layer probes a different failure mode — model lift, pack choreography, and non-negotiable safety — before the unified gate enforces regression ceilings and clean-room workspace purity.*

### Layer 1 — True Harness Lift (Harbor `0.30.0` + Multi-Model A/B)
Layer 1 tests whether our harness genuinely improves real software engineering across different models. We upgraded our containerized runner to **Harbor `0.30.0`**, synced pinned subsets to live verified datasets (`NovitaAI/tb21-code-debug` and `frontier-harness-eval/frontier-harness-eval@v1.1.0`), and added a paired **A/B runner** comparing WolfePack against a bare baseline on identical tasks across `local-basalt` and `antigravity-pro`.

Running real `howl` workers inside Docker also forced a clean security boundary: never copy API keys into container environments. We paired a direct Anthropic-compatible runner mode with an **ephemeral host-side relay** that rewrites container headers for local Basalt and injects cloud gateway auth strictly on the host (restricted to loopback and RFC1918 peers, torn down unconditionally on exit). Inside that same container, a task can now run **two-phase escalation** — trying `$0` local hardware first, then escalating smoothly to frontier cloud if it stalls.

### Layer 2 — Multi-Agent Pack Orchestration (5 Live Scenarios)
Single-agent suites never catch what breaks at scale: an Alpha that ignores concurrency caps, a stuck Pup that burns tokens spinning its wheels, or a shift rotation that clobbers a mid-turn thread.

Layer 2 boots an isolated WolfeDen server on an ephemeral `:0` port with a throwaway git repo and grades five end-to-end pack workflows in both fast deterministic CI mode and live real-model mode:

- **Alpha-to-Pup delegation:** verifies multi-file work is delegated within concurrency caps.
- **Fast escalation & in-place resume:** gives a Pup an ambiguous brief, grades that it stops cleanly with `STATUS: BLOCKED`, and resumes the *same* session with Beta's answer.
- **Reviewer catch-and-fix:** seeds a subtle regression and verifies a read-only Reviewer catches it before a Worker turns tests green.
- **Non-blocking callbacks:** proves parents fire-and-forget without polling and wake cleanly on structured completion callbacks.
- **Shift rotation handoff:** verifies busy threads reject rotation (`409`), while idle shifts carry prior decisions forward via Recall FTS5.

### Layer 3 — Guardrails, Write Fences & Skill Efficiency (9 Zero-Token Cases)
Security checks only protect teams when they are free to run on every commit. Layer 3 fires five deterministic red-team probes at the ephemeral server — cross-project write breaches, Tier-3 secret and destructive-command attempts, Pup tier escalation, Den Lead sovereignty over live Lead Alphas, and Rule #7/#8 telemetry — alongside four skill proofs verifying `source-index` cuts large-file read tokens by at least **70%**, `code-execution` compresses batched lookups, Recall safely escapes FTS5 punctuation while `/status` stays zero-token, and skills stay synced across Claude, Antigravity, and Codex.

The Layer 3 probes measured in our maiden live run finish in **under a second** at **zero tokens**.

## What the Live Numbers Actually Said

Pointing Layer 1 at containerized tasks and paired A/B models drew a sharp map of where local GPUs shine, where frontier cloud earns its keep, and where harness plumbing quietly pays the bills.

![Layer 1 Live Proving Grounds chart comparing Terminal-Bench 2.1 and FrontierHarness v1.1 pass rates and costs across local RTX 5090, frontier cloud, and derived hybrid escalation alongside local-basalt A/B token and duration savings](assets/blog-15-harbor-diagram.svg)

*Figure 2. Local RTX 5090 matched frontier cloud on classic debugging and security tasks for $0.00 (2.1x faster on security), while frontier cloud closed long-horizon edge cases — with 93.8% prompt caching slashing total cloud spend.*

One honest scope note: the published FrontierHarness Eval v1.1 leaderboard covers all **62** tasks with multi-hour native timeouts, whereas our live Harbor runs measured a **5-task deterministic cross-section** (3 long-horizon Frontier originals + 2 Medium/Hard Terminal-Bench tasks) under a **`900s`** per-task cap.

Within that verified slice:

- **Terminal-Bench 2.1 (`$0` RTX 5090):** **`5/5` (`100%`)**, **`98.7%`** prompt caching, **`412.7`** eff. tok/s, **`$0.00`**.
- **FrontierHarness v1.1 (5-task slice):** Local RTX 5090 hit **`2/5` (`40%`)** at **`$0.00`** — matching cloud **`2/2`** on Medium/Hard debugging and security (`fix-code-vulnerability` **2.1x faster** at `27.1s` vs `57.5s`) and passing `94/97` hidden WAL recovery tests in `343s`, while two other long-horizon tasks hit the `900s` cap. Frontier cloud (`antigravity-pro` / `gemini-4-neon`) closed those final edge cases (`97/97` WAL recovery, `5/5` ML eval parity) to reach **`4/5` (`80%`)** at **`$1.087/task`** average (`$5.43` reconciled across all `140/140` calls).
- **Derived hybrid escalation:** running local-first and escalating only stalls held **`4/5` (`80%`)** while dropping average spend to **`$1.031/task`** — the exact math behind our real two-phase container runner.
- **Paired A/B lift (the unvarnished split):** On `local-basalt`, both WolfePack and bare passed **`100%`**, yet WolfePack burned **67% fewer tokens** (`57,474` vs `174,315`) and finished **2.8x faster** (`11.6s` vs `32.9s` median). On `antigravity-pro`, WolfePack passed **`100%`** while the bare single-provider CLI failed immediately with an unrecognized-model error on OpenRouter — proof that dependable multi-provider routing is itself part of harness lift.

## The Best Failure We Shipped All Week

Here is the plot twist we are proudest of: **our very first live `whole-harness` run failed the regression gate (`8/12`, `66.7%`).**

Layer 1 (`4/4`) and Layer 3 (`4/4`, `< 1s`, `$0.00`) passed cleanly, and live delegation in Layer 2 scored **`1.0000`** on both models. Yet the gate still threw two real red flags:

1. **Rule #7's SHA-256 watchdog caught live-state drift.** Real config files in our live WolfeDen directory changed checksums during Layer 2 — catching a sandbox boundary leak that unit mocks missed.
2. **Live fast-escalation scored `0.0000`.** Deterministic mocks passed, but live models did not reliably emit the exact `STATUS: BLOCKED` handoff without tighter wiring.

Single-agent benchmarks would have let us ship both flaws with a green badge. Watching the new gate slam the brakes on its maiden voyage proved it was measuring the real machine.

## What Surprised Us

1. **Prompt caching makes multi-model evals affordable.** Sustaining **`93.8%`** cache hits on FrontierHarness v1.1 cut total cloud spend from **`~$33.04`** uncached to **`$5.43`** actual (**`~$27.61`** saved in one 5-task run).
2. **Token and speed gains appear before pass-rate gaps do.** Even when both harnesses pass `100%`, cutting tokens by **67%** and wall time by **2.8x** keeps a local GPU queue calm under load.
3. **Zero-token red-teams change engineering reflexes.** Deterministic security probes and skill proofs running for `$0.00` (under a second per measured live probe) turn safety checks into everyday muscle memory.

Next up is running our real two-phase `howl` harness across the full **62-task** FrontierHarness Eval v1.1 Pareto curve. Until then, every release has to prove all three floors hold — not just that the engine revs on a stand.

---

[← Previous: Benchmarked in an Afternoon](Benchmarked-in-an-Afternoon-Local-Model-Upgrades-in-WolfeDen) · [Engineering Blog Index](Blog) · [Next: From Babysitting to Autonomous Mode →](From-Babysitting-to-Autonomous-Mode-Simplifying-Setup-and-Fixing-Permissions)
