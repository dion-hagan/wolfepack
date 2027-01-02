# WolfePack & WolfeDen FAQ (Common Moments of Friction)

> Real snags, confusing alerts, and rough edges—answered in plain English with the fastest fix first.
>
> *Maintained via `/faq` (`skills/faq/SKILL.md`). Keep in sync with the in-app Guide (`/guide`).*

---

## 1. Getting Started

### "I've used ChatGPT and Claude before—where do I even start in WolfeDen?"
- **Quick fix:** Open **Settings → 2. Smart Pack Advisor**, click **Scan Hardware**, enter your monthly budget, and apply the recommended starter Pack. Then open **Projects**, point one project at a repo folder, and chat with its **Lead Alpha** instead of launching raw workers yourself.
- **Why this happens:** WolfeDen has powerful knobs (failover, local GPU slots, cron, Beads), which can look overwhelming if you try to configure everything on day one. The Smart Pack Advisor picks safe defaults for your exact machine and budget.
- **How to avoid it next time:** Start with **1 Project + 1 Lead Alpha + 1 reusable Beta**. Add local GPU Pups, Cron watchers, and a Den Lead only after your first feature ships cleanly.

### "How do I try a fresh Day-0 WolfeDen experience without touching my live data or running server?"
- **Quick fix:** Run `python scripts/first-run-sandbox.py` for an isolated Browser sandbox on `http://127.0.0.1:4199`, or add `--desktop` to launch the Electron desktop shell against the same throwaway sandbox (`--port 0` picks any free port; `--no-browser` skips auto-opening).
- **Why this happens:** Testing onboarding or desktop packaging against your real home directory risks touching live configs, transcripts, or your active `:4100` server. The **Day-0 First-Run Sandbox** (see [Glossary: Day-0 First-Run Sandbox](glossary.md#day-0-first-run-sandbox-scriptsfirst-run-sandboxpy)) strips live path overrides, blocks port `4100`, isolates desktop `userData`, and boots the 4-step **Guided First-Run Onboarding** wizard cleanly.
- **How to avoid it next time:** Use `--keep` or `--dir <path>` only when you intentionally want to inspect the temporary sandbox afterward; otherwise it cleans up automatically on exit. If you click **Skip straight to my Den** inside onboarding, the **Resume Setup** pill brings the wizard back anytime.

### "Where did the Team Den layout switcher go?"
- **Quick fix:** Nothing is missing — WolfeDen unified on the **Classic Unified Layout** (`wp-06a.90`). Open `#channels` directly in the Classic sidebar; any old `wolfeden_layout_mode` browser preference is cleared automatically on load.
- **Why this happens:** Maintaining two divergent layout modes hid nav tabs and the Pulse strip and caused UI drift. Retiring the switcher mounts Initiative and System `#channels` directly in Classic while preserving every Classic navigation tab.
- **How to avoid it next time:** Hard-refresh the browser once if an old cached tab still looks different; use the responsive window widths (Phone / iPad / Desktop) rather than a layout mode switch.

### "Why didn't my Alpha just edit the files itself?"
- **Quick fix:** That's intentional! Let your Alpha delegate multi-file work to a Beta or Pup—you'll get faster parallel progress and preserve your Alpha's frontier context for architecture and code review.
- **Why this happens:** Standing Rule #1 (*Alphas Delegate*) keeps expensive frontier brains focused on high-leverage decisions while cheaper/local Pups absorb heavy edit-and-test loops (often offloading ~85–91% of token volume).
- **How to avoid it next time:** For a tiny 1–2 line tweak, tell your Alpha *"go ahead and make this quick edit directly"*—small fixes are an explicit exception.

---

## 2. Speed, Local GPU & Performance

### "Why did my local RTX 5090 Pups suddenly crawl to a halt?"
- **Quick fix:** Check how many local Basalt Pups are running simultaneously and drop your **Local Pup Cap** back to **4** in **Command → Performance → GPU / Basalt Concurrency & What-If Playground**. Let overflow tasks spill to OpenRouter (`qwen4` / `deepseek` / `glm`).
- **Why this happens:** **Slot 2 KV Thrash** (see [Glossary: KV Thrash Risk](glossary.md#kv-thrash-risk-slot-2-kv-thrash--basalt_kv_thrash)). More than 4 concurrent Pups on a 32 GB GPU fight over the same KV-cache VRAM pool, evicting each other's context and forcing constant prompt re-reads across *all* workers.
- **How to avoid it next time:** Keep `allow_unsafe_basalt_cap` **off** and configure a low-cost OpenRouter spillover chain (`qwen4 → deepseek → glm`, ~$0.03/task) for bursts above 4 parallel workers. If you need more than 4 concurrent local Pups at all, switch engine presets instead (next question).

### "When should I switch between Quality (Basalt) and Performance (vLLM), and why did a big task skip vLLM?"
- **Quick fix:** Use the segmented **Quality (Basalt) | Performance (vLLM)** toggle in the **Tasks & Beads Cockpit** (or **Command → Performance → GPU / Basalt Concurrency**). Stay on **Quality** for deep-context work; switch to **Performance** when you want raw concurrency.
- **Why this happens:** One 32 GB card, two mutually exclusive presets. **Quality (Basalt)** (`local-basalt`, `:8085`) gives you **256k** context at a **4-slot** safe cap with **2B+1R** recommended. **Performance (vLLM)** (`local-vllm`, `:8100`, container `packrun-vllm`) trades context for throughput: **64k** context, continuous batching (`--max-num-seqs 8`) and **5–6 concurrent Pups**. A task whose prompt + file context is estimated over the **48k context guardrail** is deliberately routed away from vLLM — it spills down `helium → qwen4 → deepseek → glm` (or advises switching back to Quality) instead of crashing into the 64k ceiling mid-run.
- **How to avoid it next time:** Let the swap be graceful. The toggle **drains** active local Pups (`Draining → …`) before stopping Basalt, verifies ≥ 26 GiB free VRAM, starts vLLM and probes `:8100/v1/models` (`Swapping → …`), then **auto-rolls back** if the target engine fails to come up. For genuinely oversized briefs, narrow the file scope or switch back to Quality (256k) rather than nudging a task up to `47k`.

### "Why does a long chat thread start getting slow or forgetful?"
- **Quick fix:** Click **Compact & Handoff to Fresh Thread** (or let **Auto-Rotate** trigger) once context crosses **50–60%**, or use `/clear` when reassigning an idle Beta to a new task.
- **Why this happens:** Every turn sends the accumulated conversation through prefill, raising TTFT and diluting model attention. WolfeDen's sweet spot is **45–55% context**; auto-rotation rotates automatically after `2` compactions or `12` child runs.
- **How to avoid it next time:** Keep Auto-Rotation enabled in Settings and use **Recall** (Memory tab / `/recall`) when you need facts from an older shift.

### "Where do I see which agents are currently running vs. my spend and quotas?"
- **Quick fix:** Open **Command → Performance** for the fleet: the **Live Agent Activity Tree** (`Running / Active / Idle / Blocked` pills with click-to-jump), the **Active Agent Threads** KPI, **GPU / Basalt Concurrency & Epic Pacing** (engine preset toggle + What-If Simulator), **Fleet Scaling & KV Thrash Telemetry**, and **Pack Performance & Health**. Open **Command → Usage** for the money: the Actual Claude API Overage hero, Live Provider Quotas, Spend/Weekly/Cache KPIs, Claude Cloud API Savings, the Daily Overage vs. Offload Savings trend, Token Offload Split, and the Model Spend table.
- **Why this happens:** WolfeDen split the old combined Usage view into two focused pages. **Performance** answers "what is my fleet doing right now?" and **Usage** answers "what is it costing me?"—so live agent and GPU telemetry no longer bury spend numbers, and spend no longer buries telemetry. Command nav order is now **Tasks → Performance → Usage → Cron → Memory → Projects**.
- **How to avoid it next time:** Start at **Performance** when work feels slow or stuck (activity tree, KV thrash charts, pack comparisons); start at **Usage** before touching budgets or thresholds (quotas, overage, savings, Model Spend table).

### "What's the difference between the Activity lens and the Comms Tree lens on the Performance page?"
- **Quick fix:** Use the segmented **Activity | Comms Tree** switch at the top of **Command → Performance**. **Activity** answers "who is running, and how hard is the GPU?"; **Comms Tree** answers "who is talking to whom?": the same Den Lead → Alpha → Beta → Reviewer / Pup hierarchy plus four persisted comms edge kinds — delegation, callback, bridge, and channel — with a separate **Closing Soon — Top 4** card underneath listing the active project's nearest-landing Beads.
- **Why this happens:** Both cards are fed by one read-only `GET /api/comms-tree?project_id=...` call (schema `comms_tree.v1`) scoped to the **active project** — switching projects re-points the view and discards stale in-flight responses. The Comms Tree lens refreshes on a bounded **15s** cycle *only while the lens is visible and the browser tab is in the foreground* (a manual **Refresh** button is always there), stamps itself in your browser's local time (`Updated h:mm:ss`; `Stale — refresh failed` keeps the last good data), and is fully keyboard-driven: `↑`/`↓`/`Home`/`End` move, `←`/`→` collapse/expand or jump parent/child, `Enter`/`Space` toggles.
- **How to avoid it next time:** Read the summary line (`N agents in view · M comms edges · K live`) and the edge legend first; a `no status` chip means that session reports no status, not that it is broken. If Closing Soon shows `Leaf work — no child progress` or omits the `Lands ~` line, that is honest telemetry (leaf Beads and unavailable ETA engine), not a bug — just-closed Beads keep a `Closed recently` badge for 48 hours.

### "How do I choose the right context length for my LAN compute node, and why does 64K at 2 slots only give 32K per slot?"
- **Quick fix:** In **Settings → Compute Nodes**, use the **Starter Preset** dropdown to pick your hardware class (Apple Silicon 48 GB / 128 GB+, NVIDIA 24 GB / 32 GB+, AMD Unified, Ollama, LM Studio, or Custom), then use the context preset dropdown (32K, 64K, 96K, 128K, 192K, 256K) with the live per-slot readout and **Memory Advisory** badge. For 2 concurrent slots, **64K total (32K/slot)** is a balanced default; **128K+ total** risks swap thrash unless you have plenty of memory. Single-slot configs can handle 128K–256K comfortably.
- **Why this happens:** Slot-splitting engines (`llama-server`, `Ollama`, `LM Studio`) share the `-c` context length across all parallel slots (`-np`). A 64K total at 2 slots means each slot gets 32K of working memory for KV cache. Higher context fits bigger files and longer sessions but uses much more RAM/VRAM, slows prefill, and can cause SSD swap thrash when slots compete for KV cache. Paged-KV engines (`vLLM`, `Basalt`) give each slot its own independent KV pool.
- **How to avoid it next time:** Use the per-slot readout in the Add/Edit form and the inline quick-switcher on saved node rows to see the total/per-slot split before saving. Set **Memory (GB)** to see the dynamic **Memory Advisory** badge (Healthy / Tight / Swap Risk). The probe box shows a live `n_ctx` drift hint with a copyable restart command when the running inference server context differs from your saved setting.

---

## 3. Spend, Quotas & Warnings

### "Why are Low-Spend Mode or Over-Leverage warnings still firing when my pace is totally safe?"
- **Quick fix:**
  1. Open **Usage** and check your **active pack's** weekly `% used` vs. `days to reset` (don't confuse a parked standby provider's stale OAuth snapshot with your active pack).
  2. Open **Settings → 6. Quota & Low-Spend**: toggle **Low-Spend Mode** off if it stayed latched after switching packs, and adjust **Burn Alert ($/hr)** or Over-Leverage thresholds to match your actual sprint budget.
- **Why this happens:** Two common causes: (a) **Low-Spend Mode** can remain latched after an earlier pack hit its limit even after you switch to a fresh pack with plenty of runway; (b) a standby provider (like a parked Claude subscription) may display an older OAuth snapshot until it resets.
- **How to avoid it next time:** Keep **Auto-enable Low-Spend Mode** set to trigger only when *both* the active pack and failover packs hit their limit, and review your **Runway** (`days to 100%` vs `days to reset`) on the Usage tab before changing thresholds.

### "Why didn't my project fail over when auto_failover is on?"
- **Quick fix:** Open **Settings → 3. Packs & Failover** for that project and check the amber **Pack Bar warning badge**: (a) you have only 1 Pack — click **+ Add Pack** (failover needs a standby); (b) the mode is `Single` — click **Switch to Failover**; (c) a cooldown or human-only guard is active — the diagnostic banner names the skip reason and you can still fail over manually with one click.
- **Why this happens:** Auto-Failover is reactive but conditional: with fewer than 2 Packs, in `Single` mode, during a cooldown, blocked by a human-only policy, or with no standby Pack that has a Lead Alpha, the skip reason (`single_pack_no_standby`, `policy_mode_single`, `cooldown_active`, `human_only`, `standby_pack_has_no_lead`) is recorded in `failover_status` instead of a switch. When the primary hits its cap with no standby, the banner reads **Single-Pack Exhausted · + Add Pack**, and every attempt is audited in `#ops-pulse`.
- **How to avoid it next time:** Keep 2+ Packs in priority order with mode `Failover` and Auto-Failover ON (threshold `90–95%`). A 5h burst cap usually recovers on its own (hysteresis: under `threshold - 15%`); a 7d weekly cap means the standby is the only way to keep working — emergency standby promotes the highest-priority Pack with under `98%` headroom when nothing is below the threshold.

### "Why did Low-Spend Mode stay on Basalt (with a Docker notice) instead of switching to vLLM?"
- **Quick fix:** Nothing is broken — Low-Spend Mode still engaged. Start **Docker Desktop** (or bring the `packrun-vllm` container up) and re-run the swap; until then your `$0` backlog runs on Quality (Basalt) exactly as before.
- **Why this happens:** **Auto-switch to vLLM in Low-Spend Mode** (`low_spend_auto_vllm`) is **ON** by default, so engaging Low-Spend normally drains Quality (Basalt) and swaps to Performance (vLLM) to put 5–6 concurrent `$0` Pups on the backlog. The engine swap is skipped **gracefully** when Docker or `packrun-vllm` is offline, because blocking the throttle on a GPU restart would defeat the point of Low-Spend Mode. You get a visible notice instead of a stall.
- **How to avoid it next time:** If you never want the automatic engine shift, turn **Auto-switch to vLLM in Low-Spend Mode** off in **Settings → 6. Quota & Low-Spend** (`low_spend_auto_vllm`). Setting Docker Desktop to start with Windows makes the coupling reliable.

### "Why did a paid API fallback warning pop up when I thought I was using plan credits?"
- **Quick fix:** Open **Settings → 4. Routing & Fallback** and inspect **When Native CLI (Plan Credits) Unavailable**. Switch it to pause/failover to another subscription pack instead of falling back to pay-as-you-go API if you want strict `$0` overage.
- **Why this happens:** When your primary CLI hits a rate limit or auth expiry, WolfeDen warns you before routing onto a metered API key so you never get surprised by API charges.
- **How to avoid it next time:** Configure a priority chain in **Settings → 3. Packs & Failover** (e.g., `#1 Neon → #2 Claude → #3 Local Qwen4`) with automatic failover at `90–95%`.

### "How do Fleet Planner recommendations decide between Dispatch Now, Queue Until Quota Reset, and Local-Basalt Queue?"
- **Quick fix:** Open **Command → Performance → What-If Fleet Playground** to inspect the live quote pill and guardrails: **Dispatch Now** means quota and seats have headroom, **Queue Until Quota Reset** cites the active pack's real `days_to_reset`, and **Local-Basalt Queue** means local GPU slots are full and waiting for `$0` Basalt capacity.
- **Why this happens:** Fleet Planner forecasts directly from live pack burn telemetry (`%/day` vs `days_to_reset`), active seat counts, and the 2B/2R local-Basalt cap (including queueing large `epic`/`initiative` batches when quota headroom is tight) rather than a synthetic time-of-day discount.
- **How to avoid it next time:** Trim concurrent Betas or route excess Builders through the `$0` local-Basalt queue whenever `Days to 100% < Days to Reset`.

### "Why does my Cron watcher show `Clean (0 tokens)` (or `skipped_zero_token`), and how can I see what actually ran?"
- **Quick fix:** Click any run row on the schedule card in the **Cron** tab to open the **Cron Run Log** modal. It shows the exact pre-flight command (`check_cmd`), exit code, scrollable stdout/stderr (with a **Copy** button), duration, any action output or rendered prompt, and an **`Open Thread →`** jump button when a run spawned or updated a thread. Click **`Show all runs (N)`** to expand up to 25 retained runs.
- **Why this happens:** Zero-token watchers execute your local `check_cmd` first and skip waking an LLM whenever the check reports clean (`skipped_zero_token`), so you spend **0 tokens** while still verifying your repo or service on schedule.
- **How to avoid it next time:** Nothing is broken—`Clean (0 tokens)` means your watcher checked and found no issues. If you want to verify a watcher's trigger path, click **Run Now** and inspect the Run Log modal to confirm `check_cmd` and `trigger_on` (`nonzero`, `output`, or `always`) match what your script emits.

### "Why does Lights & Signals inside Cron show `standby_degraded`, and why are non-P0 Hue pulses muted at night?"
- **Quick fix:** Nothing in **Schedules** is broken. Click **Refresh Status** (queries `GET /api/hue/status?fresh=1`) after pairing your bridge (`hue pair`) or installing `hue-cli`. Use **Dry-Run Preview** to inspect the exact safe `argv` without touching physical lights.
- **Why this happens:** When `hue-cli` is missing or the Bridge is unreachable, `local.hue-alerts` degrades cleanly to `standby_degraded` (`0` circuit-breaker trips). During **Quiet Hours (`22:00–07:00` local)**, non-incident signals (`attention`, `celebrate`, `calm`) are muted and always enforce `--if-on`, while P0 `incident` alerts downshift to `Desk 1, Desk 2` unless an explicit target is given.
- **How to avoid it next time:** Open **Command → Cron → Lights & Signals** (`#command/cron/lights`) to verify the Quiet Hours badge and run dry-run previews; Bridge credentials stay strictly in the OS Vault and are never read by WolfeDen UI or Pups.

### "Why does the Den Lead only get alerted about ready work?"
- **Quick fix:** Nothing is broken — the Ready-Queue watcher stays silent by design when there is no work to route: no `.beads` store (`no_beads_store`), zero matching ready Beads (`queue_empty`), or every live seat busy (`lead_alpha_busy`). It pings `#den` only when a project has no live Alpha seat **and** matching ready Beads are actually waiting, at most once per 30 minutes per project.
- **Why this happens:** CEO decision brg_00663fd37f: a seatless project with an empty queue is not stalled, so alerting the Den Lead about it is noise. The alert exists for the one case that costs work — ready Beads sitting unrouted because no live, replyable seat can take them.
- **How to avoid it next time:** Read the per-project `skip_reason` from `GET /api/ready-queue-watcher/status` to see why a project stayed quiet, and boot or re-point the project's Lead Alpha seat when the `no_live_lead_alpha` alert does fire.

---

## 4. Permissions, Safety & Fencing

### "Why did my safe dev commands (`cd <worktree> && pytest …`, `python scripts/*.py`) stop asking for allow-list approval?"
- **Quick fix:** Nothing is broken — in Gate 0's default **`autonomous_in_fence`** mode, safe in-fence dev chains are auto-approved (and audited) without an allow-list prompt. If this project should prompt instead, switch it to **Strict Allow-List** under **Project Drawer → Permissions → Gate 0 Execution Mode** (relaxing a strict project back requires Human/CEO approval).
- **Why this happens:** The project runs Gate 0 mode **`autonomous_in_fence`** (the default): the hard Tier-3 red-lines and the worktree/project path fence are evaluated first, and every remaining safe in-fence dev chain is auto-approved and audited to `gate0-tool-audit.jsonl` (secrets redacted) instead of stalling on the allow-list.
- **How to switch / verify:** Open **Project Drawer → Permissions → Gate 0 Execution Mode** — the pill shows the active mode, and `GET /api/projects/<id>/permissions` reports the server-resolved `gate0_mode`. A sensitive project can opt into **Strict Allow-List** in one click (only preset/rule-matched commands auto-approve). Relaxing a `strict_allowlist` project back to `autonomous_in_fence` requires Human/CEO approval — a Den Lead's switch attempt gets `403 human_approval_required`.
- **What stays blocked:** Always, in both modes: the Tier-3 red-lines (secrets like `.env`/`.ssh`/keys, destructive ops such as `git push --force` or production/billing CLIs, shell/interpreter evasion, Tier-3 `:4100` admin routes, untracked headless subagents) and any out-of-fence/cross-worktree read or write, which fails closed as `fail_closed:fence_violation`.

### "Why did an agent get blocked with `403 human_approval_required`?"
- **Quick fix:** Approve or deny the pending card directly in WolfeDen's approval banner—agents intentionally cannot self-approve **Tier-3** actions.
- **Why this happens:** The action touched a **Tier-3 Hard Wall**: secrets (`.env`, `.ssh`, API keys), a file write outside the project's `root_cwd` / `extra_dirs` fence, a destructive/external command (`git push --force`, production/billing mutations), or a Model Stack change.
- **How to avoid it next time:** If a project legitimately needs write access to a sibling folder (like a worktree parent directory), add it once under **Projects → Extra Dirs (`rw`)**. For routine test/build commands inside the repo, approve them with **Allow for Project (Tier 2)** so Betas and Alphas handle future runs automatically.

### "Why won't my Tier-3 action card auto-pick after 10 minutes like the other cards?"
- **Quick fix:** Nothing is broken — that is the design. **Tier-3 cards** (claiming `tier: "tier3"`, `human_only: true`, or `requires_human_approval: true`) carry the crimson **"Tier-3 · Human Only"** badge and wait for **you** to answer them directly, even with Auto Decision-Card Mode ON.
- **Why this happens:** Tier-3 decisions need explicit human CEO approval. The ≥10m auto-decide sweep skips Tier-3 cards, no `Auto in …` countdown is ever shown for them, and any automated resolve attempt is refused server-side with `403 tier3_autopick_forbidden` — the card is never silently answered for you.
- **How to avoid it next time:** If a card *should* be routine-auto-pickable, do not mark it Tier-3 (drop `tier` / `human_only` / `requires_human_approval` and keep its scope `routine`). If you see `tier3_autopick_forbidden` in a log, an agent or timer tried to auto-pick a human-only card — that refusal is the guardrail working.

### "Why did the Den Lead get `403 live_lead_seat_exists` when trying to talk to a project's Beta?"
- **Quick fix:** Let the Den Lead route the request through that Pack's **default Alpha seat** via `#<project-slug>` **Bridge Inbox** (or **Direct Dispatch** if urgent).
- **Why this happens:** **Project Sovereignty** prevents two bosses from giving conflicting orders to the same project's Betas and Pups. When a Pack has **any live registered Alpha seat** — its Lead Alpha or a domain-Alpha seat — the Den Lead steers through that seat rather than reaching around them; the `403` response names the live seat's `alpha_handle`.
- **How to avoid it next time:** Always coordinate cross-project work through `#project` Bridge memos (aim at `#project/@handle` when one seat owns the domain); reserve direct wakes for Packs that currently have no live seat.

### "Who can edit a project's Pack domain-Alpha roster?"
- **Quick fix:** Only the **Human/CEO** in an authenticated WolfeDen browser session: open the **Project Drawer → Packs** tab, edit handles, domains, label affinity, bound threads and the default seat, and save. Demo mode, agent-identity sessions, unauthenticated viewers and the Den Lead's browser path all see a read-only roster (the gate fails closed).
- **Why this happens:** The roster decides which Alpha leads which domain of a Pack and who receives its Bridge mail and ready-queue wakes, so `PATCH /api/projects/<id>/packs/<pack_id>` re-checks Human/CEO authority server-side. A seat's `model_stack_id` is deliberately not editable there — stack changes stay behind the Tier-3 **Model Stack Proposal** flow.
- **How to avoid it next time:** If the edit controls never appear, you are not in an authenticated browser session (the gate is the server-injected human-session token). Ask the Human/CEO for seat changes, and route stack changes through the stack-proposal flow.

### "Why did my project-scoped token get `403 cross_project_denied` from `/api/comms-tree`?"
- **Quick fix:** Nothing is broken — that is the intended fence. A project-scoped (Halo-style) token may only read its **own** project's tree, and `?scope=fleet` is refused for it outright. Portfolio-wide views come from `?scope=fleet` (Human browser session, strict-loopback caller or Den Lead-tier caller only), or from a cross-project single-project read: a Human browser session, a Den Lead-tier caller or an unscoped agent credential, each naming the target explicitly with `?project_id=<slug>`.
- **Why this happens:** `GET /api/comms-tree` resolves the caller through the shared project fence. A credential-free request from **strict loopback** (no bearer / thread-id / human token, no proxy-hop header, loopback `Host`) is served read-only as a Human-shaped caller — the local terminal HUD path (e.g. `halo-voice hud`) — while every other unauthenticated caller gets `401`. Humans, Den Lead-tier callers and unscoped agents must name a `project_id` (`400 project_id_required` when missing) and may read **any** project; a project-scoped token that names a different project is refused with `403 cross_project_denied`, while naming its own (or omitting it) reads its own project. `?scope=fleet` merges the whole fleet (Den Lead + every project's live threads) into one `comms_tree.v1` payload (`scope: "fleet"`, a `projects[]` summary, per-row `closing_soon` attribution) and is limited to Human, strict-loopback and Den Lead callers — every other tier fails closed with `403 cross_project_denied`. The route is strictly read-only — no writes, no LLM calls — and every collector degrades to empty rather than failing.
- **How to avoid it next time:** For portfolio-wide views use `?scope=fleet` (Human, strict-loopback or Den Lead) or the Performance page's active-project lens; do not mint cross-project Halo tokens for the Comms Tree. A `404 project_not_found` means the slug itself is wrong — the fence resolves before the project lookup, so it only appears for callers already allowed to name that project.

### "Why did Den Lead get `403 human_approval_required` when trying to switch between Basalt and vLLM?"
- **Quick fix:** That is the intended default, not a bug. Den Lead should emit an allowlisted **action-card** targeting `POST /api/fleet/engine-mode`; you approve it in the banner and the swap runs under your authority.
- **Why this happens:** Swapping the local GPU engine is a **Tier-3 Hard Wall**. It stops a running inference server, takes an exclusive `swap_hold` on the 32 GB card so both engines never load at once, drains live Pups, and can roll back. `allow_den_lead_engine_switch` in `/api/fleet/policy` defaults to **OFF**, so `/api/fleet/engine-mode` rejects every non-Human caller — Den Lead included.
- **How to avoid it next time:** If you genuinely want the Den to change engine presets on its own, turn **Allow Den Lead Autonomous Engine Switching** ON in Settings (a Tier-3 CEO opt-in). With it ON, Den Lead may swap directly at Tier-2; with it OFF, the action-card path is the only route. Note that **Release Stuck Hold** recovery stays Human-only either way.

### "Why did a Pup stop early with a warm amber `Blocked` badge?"
- **Quick fix:** Open the Pup's `STATUS: BLOCKED` summary, answer its 1–2 concrete questions, and resume it **in place** (`howl run --resume <session_id> --run-id <run_id>`)—or let its parent Beta handle it.
- **Why this happens:** **Fast Escalation** stops Pups after 2 failed attempts on the same fix/test so they preserve partial work instead of burning tokens spinning in circles.
- **How to avoid it next time:** Give Pups tight, concrete briefs (exact files, test command, acceptance criteria) so they rarely hit ambiguity.

### "Why does deleting a project make me type its exact name?"
- **Quick fix:** Copy the project name from the dialog and paste it into the type-to-confirm box — **Confirm** unlocks only on an exact, case-sensitive match. **Cancel** or **Escape** changes nothing.
- **Why this happens:** Project, profile, and pack deletes are permanent — they take the resource's worktrees, sessions, and history with them — so WolfeDen shows an **Impact Confirmation** (see [Glossary: Impact Confirmation](glossary.md#impact-confirmation)) with bulleted impacts, plus type-to-confirm for names that no single click should destroy.
- **How to avoid it next time:** Nothing to fix: that is the intended guardrail. If the dialog ever fails to appear, the action is blocked (fail closed) rather than falling back to a one-click native prompt — reload WolfeDen and retry.

---

## 5. Projects, Worktrees & Git

### "Why did I get `429 bridge_cooldown_active` or `429 bridge_hop_limit_exceeded`?"
- **Quick fix:** Wait for `retry_after_sec` (default `30s`)—and if you're answering an incoming Bridge message, use the **Reply** endpoint instead of sending a new Dispatch.
- **Why this happens:** Bridge Direct Dispatch has built-in circuit breakers (max `2` hops, `30s` cooldown) to stop two Alphas from triggering an expensive infinite ping-pong loop.
- **How to avoid it next time:** Default to **Bridge Inbox** (async, zero cooldown interruption) for FYIs, feature requests, and handoffs; use **Direct Dispatch** only when genuinely blocked right now.

### "How do I route a Bridge message to one domain Alpha seat?"
- **Quick fix:** Address the seat explicitly: `#<project>/@<handle>` (add `/<pack>` before the handle when several Packs register the same one), or send `"target_alpha_handle": "<handle>"` in the payload. Bare `#<project>` / `#<project>/<pack>` always lands on the Pack's **Default Alpha** seat.
- **Why this happens:** Registered **Domain Alpha** seats give one Pack several specialists, so the Bridge must know which seat a memo or dispatch is for. Handles are matched strictly (lowercase letters, digits, `-`/`_`, max 24 chars): malformed syntax is `400 bridge_target_invalid`, a handle that does not normalize is `400 alpha_target_invalid`, inline and payload handles that differ are `409 alpha_target_conflict`, an unknown handle is `404 alpha_target_not_found`, and a handle seated in several Packs without a Pack scope is `409 ambiguous_alpha_target`. There is never a silent fallback to another seat.
- **How to avoid it next time:** Prefer the **Inbox** for seat mail (it needs no live thread). A **Direct Dispatch** to a non-default seat whose thread is not live returns `409 alpha_seat_offline` — only the default seat still auto-boots when offline, so check the seat is running before spending someone else's stack.

### "What happens when I approve a Model Stack proposal?"
- **Quick fix:** Nothing extra — the approval is the whole cutover. WolfeDen atomically switches the project and its **primary Pack** onto the approved stack, updates every registered seat of that Pack, then hands each **live** seat's thread onto the new stack's Alpha model: spawn `<handle> · Stack Cutover`, mark the old thread `rotated_to`, rebind the seat, and log one `stack_cutover` pack event with the per-seat results.
- **Why this happens:** Stack changes are spend decisions (Tier-3, Human-only), and with registered **Domain Alpha** seats the approval must move every affected live seat, not just metadata. The run is idempotent — a seat already on the target stack is never re-spawned (`already_on_stack` repairs the binding) — legacy Packs without registered seats are untouched (their lead picks the new stack up at its next launch), and a dismissal changes nothing and wakes nobody.
- **How to avoid it next time:** Read the resolve response's `cutover` summary (`seats[].action`: `handed_off` / `already_on_stack` / `spawn_failed`) and the Pack's event log; a retry after a partial failure re-attempts only the seats that actually failed.

### "Why didn't the Den Lead switch to the new Model Stack I saved?"
- **Quick fix:** When a Den Lead seat is **live**, **Save Den Lead** now opens a confirmation modal instead of saving silently: pick **Save & Rotate Seat to the new stack** (recommended — it writes `den-lead.json` and immediately relaunches a fresh seat on the new stack, handing over the durable context and the seat's custom title; nothing running is killed) or **Save Metadata Only** (writes `den-lead.json` now; the live seat keeps the old stack until you relaunch it manually). **Cancel** changes nothing. With no live seat — or an unchanged stack — the save stays direct and no modal appears. The manual path below is the fallback and still applies to both cases:
  1. If **Model Stack** and **Den Lead Seat Thread** are missing, set UI Mode to **Power User** (Settings → **0. Appearance & UI Mode**) — both are Power-tier rows — then open Settings → **1. Den Lead** (the "Den Lead (Meta-Alpha)" card).
  2. Choose the new **Model Stack**.
  3. Set **Den Lead Seat Thread** to **(Auto - launch on demand)** — or archive the old Den Lead thread first.
  4. Click **Save Den Lead**: it only writes the new stack into `den-lead.json` and never rotates the live seat.
  5. Click **Launch / Focus Den Lead Seat** — with the binding cleared, WolfeDen boots a fresh Den Lead seat on the new stack's Alpha model and rebinds it. (API alt: `PATCH /api/den-lead` + `POST /api/den-lead/launch` with `{"force_new": true}`; both are Human/CEO-only.)
- **Why this happens:** Three layers stack up. (a) The two controls sit behind `data-ui-tier="power"`, so Standard mode hides them (Settings search still reveals them with a "Power User" pill). (b) **Save Den Lead** (`PATCH /api/den-lead`, Human-only) only updates `den-lead.json` metadata (`alpha_handle`, `thread_id`, `model_stack_id`, `direct_wake_policy`, …) — the currently live Den Lead thread keeps running on the old stack. Since wp-bl9.9, when a seat is live the save opens the Save & Rotate Seat vs Save Metadata Only modal, so this two-step decision is explicit instead of silent. (c) **Launch / Focus Den Lead Seat** (`POST /api/den-lead/launch`) *reuses* the live bound thread (`reused: true`) instead of spawning on the new stack — unless the seat-thread binding is cleared, the old thread is archived, or `force_new: true` is passed. Nothing is broken; the relaunch step is simply the switch.
- **How to avoid it next time:** This is the *manual* path only — project stacks never need it. When the seat is live, prefer the save modal's **Save & Rotate Seat** action: it is the same manual move in one click (PATCH + `force_new: true` relaunch with the custom title carried over). Approving a Model Stack proposal runs the automatic `stack_cutover` ("What happens when I approve a Model Stack proposal?" above), and a Global Failover that exhausts the Den Lead's own stack rotates it automatically (`_rotate_den_lead_on_failover` spawns a `den_lead`-role takeover on the promoted pack's Alpha model and rebinds `den-lead.json`). Related: [Glossary: Den Lead](glossary.md#den-lead), [Glossary: Model Stack / Pack Profile](glossary.md#model-stack-pack-profile), and the **Projects & #bridge** (Feature 03) / **Stacks & Failover** (Feature 06) guide pages in `/guide`.

### "Why did my Beta thread archive and open a new one when I gave it work in another branch?"
- **Quick fix:** Nothing was lost! Look for the fresh `0%`-context shift under the same Beta name—its previous transcript is safely archived and searchable in **Memory → Recall**.
- **Why this happens:** WolfeDen reuses idle named Betas across git worktrees via `/clear` with `cwd`, automatically archiving the completed shift and its finished Pups so the sidebar stays clean and the new branch starts with fresh context.

### "How do I save and reuse a Tasks filter/sort/group combination (like P0 grouped by Initiative)?"
- **Quick fix:** On the **Tasks** tab, configure your desired layout, priority/pack/agent/initiative filters, search, sort order, and **Group by Initiative** toggle, then click **`+ Save View`** in the **Views** strip, enter a name (e.g., `P0 - Initiative`), choose **Project** or **Global** scope, and click **Save View**.
- **Why this happens:** Re-applying multi-control filters after every reload or tab switch wastes time. Saved Views persist to `~/.wolfepack/beads-saved-views.json` via `/api/beads/views`, remember your active view per project across reloads, and show a **`Modified`** badge + one-click **`Update View`** button whenever you tweak filters on an active view.
- **How to avoid it next time:** Use **Project** scope for project-specific initiative views and **Global** scope for portfolio-wide views (such as `P0 - Initiative`) you want available across every project. Use the inline edit (`✎`) and delete (`×`) buttons on any view pill to rename or clean up views without leaving the board. For a standing domain-first cut, use the **Lane** bar above the Initiatives strip (`All Lanes` + one pill per Domain Alpha seat + `Unassigned / Cross-Lane`) — it persists per browser and falls back to `All Lanes` when a seat leaves the roster.

### "Why are routine Pulse, Beta, Bridge, or Bead status HTML cards missing from my Inbox?"
- **Quick fix:** Click **Show routine status** in the **Inbox** sidebar (next to the **Curated** badge) — or pass `?include_all=1` to `/api/inbox/outputs` / `/api/inbox/artifacts` — to reveal filtered-out cards. Filtered-out cards show a `Status` pill in the list and `Routine status` in the viewer, while unread badges and peek strips stay curated.
- **Why this happens:** The Inbox defaults to a **curated** high-signal feed so user-requested deliverables, mockups, specs, audits, and action-required cards aren't buried under routine status rollups.
- **How to avoid it next time:** Agents can explicitly opt a card **in** with `<!-- inbox:include -->`, `data-inbox="include"`, or fence info tags (`html inbox`, `html mockup`, `html design`, `html summary`, `html audit`, `html decision`), or opt it **out** with `<!-- inbox:exclude -->`, `data-inbox="exclude"`, or fence info tags (`html status`, `html no-inbox`, `html bead`).

### "My agent produced a great mockup, report or screenshot in chat — how do I keep it with the Bead instead of losing it in scrollback?"
- **Quick fix:** Click **Attach** on the chat card, a right-sidebar Artifact, or the Inbox viewer and pick the Bead — or drag files straight onto the **Attachment Gallery** on the Bead show page (or `python <wolfepack-path>/scripts/bead-attach.py`). The Bead's **Progression Story** card then lists every deliverable in order with a stage badge, and the paperclip count pill on the bead card / Preview Deck row shows how many are attached.
- **Why this happens:** Chat output is ephemeral — threads compact and rotate — but Bead attachments live in a git-native sidecar with content-hash dedup, so the deliverable survives compaction, shift handoffs and PR merges, and stays reviewable in one place.
- **How to avoid it next time:** Tag deliverable fences (`html mockup` / `html design` / `html audit`) so they are auto-captured to the Progression Story; keep files under the 10 MB snapshot cap; if a session type is fence-protected (e.g. a Den Lead is read-only) the Attach flow shows the exact fence message instead of failing silently, so attach from an authorized session.

### "Why did an [Auto-Recovered] Bead suddenly appear in my Tasks board?"
- **Quick fix:** Open the Bead, read its drop cause and the linked Bridge memo or source thread, confirm the work is still wanted, attach it to the right Initiative epic (`PATCH /api/beads/<id>` with `{"parent": "<epic-id>"}`), then either execute it or close it with a reason (duplicate / no longer needed).
- **Why this happens:** The built-in **Task Recovery Watchdog** (`builtin-task-recovery`) swept Bridge logs, the commitment ledger, and shift-rotation state and found a request, decision card, or commitment that was never Bead-ed. After the grace window (`min_drop_age_minutes`, default `15`) it files an idempotent `[Auto-Recovered]` Bead so the work is not lost to a compaction or shift rotation.
- **How to avoid it next time:** Bead committed work before your thread rotates. If a card keeps coming back with a wrong or stale owner, raise `min_drop_age_minutes` (or disable `auto_file_beads`) under `PATCH /api/task-recovery/config`. Never delete the Bead's `[recovery-key:<fingerprint>]` marker while it is open — it is what stops the next scan filing a duplicate.

### "How do I check if any Bridge memos or cards were dropped across a compaction or shift rotation?"
- **Quick fix:** Open the **Zero-Drop Health KPI** pill in the Pack Health Cockpit or the Tasks page to open the **Drop Recovery Audit Drawer**, `GET /api/task-recovery/status`, or run `python <wolfepack-path>/scripts/task-recovery-audit.py --limit 50`. A healthy pack reads `dropped_24h: 0` and `recovery_rate_pct: 100.0`. To see what a sweep *would* do without writing anything, add `--scan` (or `POST /api/task-recovery/scan` with `{"dry_run": true}`).
- **Why this happens:** Compaction and rotation are invisible failure modes — a thread can rotate with an un-beaded commitment and nothing errors. The watchdog reconciles Bridge replies and resurfaced cards against the drops ledger, so both the audit drawer and the CLI report what was at risk, per shift, with recovery latency.
- **How to avoid it next time:** Check the KPI before an Alpha goes idle or hands off a shift, and keep `GET /api/cockpit/health`'s `task_recovery` / `task_drops` counters in your drain pass. Every scan is zero-token, so there is no cost reason to skip the check.

### "Why did my old custom schedules disappear after the upgrade?"
- **Quick fix:** Nothing was lost. Open the **Cron** tab: the workflows you had hand-made schedules for now appear as built-ins (`builtin-sprint-retro`, `builtin-anti-standstill`, `builtin-task-recovery`, `builtin-den-sla`), enabled by default, with their run history and your enabled/disabled choice carried over. Edit or toggle the built-in in place — you never need to recreate it.
- **Why this happens:** WolfeDen upstreamed the Sprint Retro, Overnight Anti-Standstill, Zero-Drop Task Recovery, and Den Lead SLA watches as built-in default schedules. On upgrade, the legacy custom copies (matched by their known ids, or by a workflow name + cadence signature) are absorbed into the built-ins: run history merges (deduped by run id), counters sum, sidecar run logs move, and the custom record is removed so no cadence can fire twice. The migration is idempotent — re-running it changes nothing.
- **How to avoid it next time:** A legacy custom schedule whose name and cadence the reconciler does not recognize is deliberately left in place (reported as *unresolved*) rather than merged into the wrong built-in — disable or delete it yourself, or align its name/cadence with the built-in workflow and let the next startup reconcile it.

### "Should I build this as a Core change or a WolfeDen Plugin?"
- **Quick fix:** Start with a **Zone B Plugin** (`~/.wolfepack/plugins/` or `plugins/examples/`) whenever an extension point exists — themes, saved views, personas, guide extensions, skills, schedules, notifiers, chat cards, cockpit widgets, composer actions, compute providers, companion cards, and `jobs.async@1.0.0` background jobs all ship without touching tracked Core files. Run the **3-Gate Core-vs-Plugin Decision Tree** (`skills/core-vs-plugin/SKILL.md`):
  1. **Gate 1 (Agent Pre-Build Pushback & Steer):** Before coding, classify Core (Zone A/C shared infrastructure: queues, auth/permissions, 4-Zone fence, lifecycle) vs Plugin (Zone B). Push back and steer toward a plugin whenever an extension point covers the need.
  2. **Gate 2 (Local Preflight Hard-Block):** `plugin_contracts.py`, `scripts/check-monolith-freeze.py --strict`, and the 4-Zone fence automatically block zone violations, unsafe CSS/scripts, reserved route prefix shadowing, banned L4 paths, and Core secret/auth mutations.
  3. **Gate 3 (Upstream PR Maintainer Call + `GRADUATION_PENDING`):** When a capability truly needs a new Core contract or graduates from a local plugin into upstream Core, propose it via an OSS PR. Preflight flags absorbed capabilities with `GRADUATION_PENDING` so maintainers decide cleanly without breaking user upgrades.
- **Why this happens:** Editing Zone A Core for custom features creates merge conflicts on every upgrade and risks breaking shared security invariants. Keeping customizations in Zone B lets Core fast-forward like firmware.
- **How to avoid it next time:** Aim for the lowest plugin layer (L0 declarative → L3 subprocess RPC) and check the 19-contract catalog in `/guide` → **Plugins** (or `docs/wiki/Plugins-Overview.md`) before touching `server.py` or `index.html`.

### "Why does WolfeDen use SQLite WAL instead of Redis/Postgres for background jobs?"
- **Quick fix:** You do not need to install or run Redis or Postgres. Core ships an embedded **SQLite WAL Async Job Runner** (`packages/wolfeden/job_runner.py`, Zone C `~/.wolfepack/local/jobs.db`) with stdlib Python only — plugins hook into it through **`jobs.async@1.0.0`** (`contributes.jobs`, `GET /api/plugins/jobs`).
- **Why this happens:** WolfeDen is designed for **local-first desktop and Electron packaging**. Requiring an external Redis or Postgres daemon adds installation failures, port conflicts, backup drift, and ops overhead. SQLite in WAL mode provides **zero external daemon**, **zero ops overhead**, and **single-file crash safety**, plus per-lane concurrency locks (`gpu: 1`, `media: 1`, `io: 4`, `default: 4`), database-backed slot occupancy, exponential backoff retries (`dead_letter` on exhaustion), startup `recover_crashed_jobs()` reconciliation, and bounded SSE progress streams (`/api/jobs/stream`).
- **How to avoid it next time:** Never add a Redis or Postgres sidecar for local background tasks. Core jobs register handlers on `job_runner.py`; plugin jobs declare `contributes.jobs` (see `plugins/examples/community.wolfepack.async-jobs/`) and let Core execute them inside isolated subprocess-RPC containment while quarantining `standby_degraded` plugins cleanly.

### "Why didn't Send Now interrupt the agent?"
- **Quick fix:** In the current **Honest Busy Composer**, pressing plain `Enter` while the agent is streaming always clicks **Queue #N** (safe next-turn enqueue) instead of killing the active turn. To stop the running turn and send immediately, click the ember **⚡ Send Now** button or press `Ctrl+Shift+Enter` (`Cmd+Shift+Enter` on macOS). On an already-queued row in the **Up Next Queue**, click **⚡ Send Now** to promote and interrupt with that item.
- **Why this happens:** Older versions showed a `Send Now | Send Later` toggle where "Send Now" only meant "send on the next turn" without interrupting the running process. That legacy toggle is now visually retired (`.sr-only`) so **Queue #N** and **⚡ Send Now** both do exactly what their labels promise — backed by `POST /api/sessions/<id>/interrupt` and an interrupt reservation lock that stops background wakes from stealing the freed turn.
- **How to avoid it next time:** Check the button label before submitting: **Queue #N** waits cleanly for the current turn to finish; **⚡ Send Now** interrupts right now (and shows `"Stopping turn & sending…"` until the server acknowledges). If an interrupt fails, your draft stays intact in the composer so you can retry without losing text.

### "How do I reorder queued messages?"
- **Quick fix:** Open the **Up Next Queue** tray directly above the composer and drag any unlocked row by its **`⋮⋮`** grip handle (works with mouse, iPad touch, and iPhone touch via Pointer Events) — or focus a row/grip and press **`Alt+ArrowUp`** / **`Alt+ArrowDown`**. On phones, you can also tap **`···`** on a row and pick **↑ Move Up** or **↓ Move Down**.
- **Why this happens:** The Up Next Queue shows the true server execution order across your messages (**You**), incoming Bridge dispatches (**Bridge · @handle**), Beta callbacks (**Beta · `<name>`**), and routine updates (**Child update**). Reordering persists immediately via `POST /api/sessions/<id>/queue/reorder`, and dragging an item across the **Held — won't auto-send** divider atomically holds or resumes it.
- **How to avoid it next time:** If a reorder request fails (for example while offline), WolfeDen automatically rolls the list back to the server order and shows a **Retry** button beside the one-line error banner.

---

## 6. Skills, Providers & Remote Access

### "Does my agent change when the provider switches?"
- **Quick fix:** Partly, yes. Durable work — Beads, notes, and role assignments (Alpha / Beta / Pup / Reviewer) — is managed in WolfeDen's registry, not inside the provider. But the model behind the seat does change (expect a different voice and reasoning style), and a failover may wake a different Lead Alpha — the promoted Pack's — on a fresh thread carrying only a bounded handoff. To see what actually crossed over, check the failover line in `#ops-pulse`, the Bead's Progression Story, and **Recall** (Memory tab / `/recall`).
- **Why this happens:** Three things move differently when the provider changes:
  1. **WolfeDen assigns roles and seats.** A seat's role is assigned in WolfeDen (`/init`, the Pack roster, or `howl run --role`), and the [Glossary: Model Stack / Pack Profile](glossary.md#model-stack-pack-profile) maps roles to that stack's provider/model. On a [Glossary: Pack Failover](glossary.md#pack-failover), the promoted Pack's Lead Alpha is woken with a handoff note, and the takeover thread starts fresh from a budget-capped summary (open Beads, commitments, decisions, inbox): over budget, inner detail is clipped, and if the manifest cannot be built the thread gets a safe ordinary handoff — nothing is guessed.
  2. **Standing instructions are synced; everything else arrives by handoff.** `sync-skills` delivers the same canonical standing-rules body and skills to Claude Code (`~/.claude/rules/wolfepack-standing-rules.md` + `~/.claude/skills/`), Antigravity (`~/.gemini/config/plugins/wolfepack/rules/AGENTS.md` + its `skills/`), and Codex (the managed block inside `~/.codex/AGENTS.md` + `~/.codex/skills/`). What a session additionally has on a runtime — project rules, earlier conversation — is only what the supplied handoff and context carry there; each runtime keeps its own transcript.
  3. **Prior conversation is not guaranteed to follow.** [Glossary: Recall](glossary.md#recall) can search older transcripts (Claude Code, Antigravity, Codex, Pup runs) on machines where they exist, but a fresh thread only absorbs its manifest and handoff note. The new model may reason, phrase, and prioritize differently — there is no blanket promise of identical memory or behavior.
- **How to avoid it next time:** Bead commitments before you expect a switch, and name yourself on Beads and notes so any runtime can pick the thread up. The [Glossary: Task Recovery Watchdog](glossary.md#task-recovery-watchdog) files `[Auto-Recovered]` Beads for some — not all — un-beaded items it can trace, and a [Glossary: Shift Handoff](glossary.md#context-compaction-vs-shift-handoff-vs-clear) writes the structured summary a rotation relies on. Keeping 2+ Packs in failover order (the **Stacks & Failover** guide page in `/guide`) makes the switch planned; note that a standby Pack only takes the primary back automatically for opted-in projects (priority failback), so plan a manual promotion otherwise. After a switch, re-check rather than assume: ask the new seat to summarize from the Bead, and use **Recall** for details the handoff did not carry.

### "How do I create or clean up a shell shortcut for WolfePack scripts across Windows, macOS, and Linux?"
- **Quick fix:** Use the `/alias` skill (or run `python scripts/shell-alias.py detect --json`, `check <name> --shell <shell> --json`, and `add <name> --script <path> --shell <shell> --dry-run --json` first). Preview the diff, remove `--dry-run` to apply, and run the printed reload command (`. $PROFILE`, `source ~/.zshrc`, or `source ~/.bashrc`).
- **Why this happens:** Hand-editing PowerShell 5.1 profiles with `Set-Content` adds a UTF-8 BOM, and bare aliases break argument forwarding, `--cwd`, or scoped environment variables. `scripts/shell-alias.py` writes UTF-8 (no BOM) with LF line endings inside an idempotent `# >>> wolfepack-aliases >>>` managed block (or dedicated `.fish` function file) and checks for builtin/`PATH` collisions first.
- **How to avoid it next time:** Keep all shortcuts managed with `shell-alias.py add/update/list/remove` so removing the last entry cleans up the block without touching unrelated profile lines. On Windows, sync both PowerShell 5.1 and PowerShell 7+ profiles when both exist.

### "I created a new skill, so why can Claude Code see it while Antigravity (Neon) or Codex can't?"
- **Quick fix:** Run:
  ```bash
  python C:/code/wolfepack/scripts/sync-skills.py
  python C:/code/wolfepack/scripts/sync-skills.py --check
  ```
  Then start a fresh session (already-open sessions load their skill index at startup).
- **Why this happens:** Each runtime reads skills from a different global directory (`~/.claude/skills/`, `~/.gemini/config/plugins/wolfepack/skills/`, `~/.codex/skills/`). Writing to only one directory leaves the other runtimes blind.
- **How to avoid it next time:** Always author skills in `C:/code/wolfepack/skills/<name>/SKILL.md` and run `sync-skills.py` (see `/create-skill`).

### "How do I open WolfeDen from my phone or tablet away from my desk?"
- **Quick fix:** Open **Settings → 10. LAN Hub Access**, enable **LAN Hub Mode** (optionally pinning `lan_hub_host` to your Tailscale `100.64.0.0/10` IP), restart WolfeDen, and scan the **Pairing QR Code** from your phone or Mobile Companion.
- **Why this happens:** WolfeDen keeps access fail-closed on a Single-Hub workstation model. Every non-loopback device pairs with a constant-time session token over local Wi-Fi or your private Tailscale tailnet — no public tunnel required.
- **How to avoid it next time:** Use **Tailscale** for away-from-home access and rotate the pairing token anytime (`POST /api/lan-hub/rotate-token`) if a device is lost.

### "Why don't Web Push notifications or install prompts turn on when I open WolfeDen over LAN HTTP (`http://192.168.x.x:4100`) on iPhone or iPad?"
- **Quick fix:** On iOS 16.4+, add WolfeDen to your Home Screen (**Share → Add to Home Screen**) and open it over **HTTPS** (for example, Tailscale HTTPS) when you want notification or install opt-ins. Over plain HTTP LAN, WolfeDen still works normally with zero errors — those opt-ins simply stay off.
- **Why this happens:** Browsers only allow install prompts, background workers and Web Push on **secure origins** (`https://` or `localhost`), and iPhone/iPad additionally require the app to be launched from the **Home Screen** once installed. WolfeDen checks every one of those conditions before doing anything and fails closed: it never asks for notification permission on its own, so nothing breaks or spams you over LAN HTTP.
- **How to avoid it next time:** Bookmark WolfeDen to your Home Screen via **Share → Add to Home Screen** for the notch/home-indicator safe-area full-screen layout, and use an HTTPS origin whenever you want the notification opt-in.
