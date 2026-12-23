# Spec: $20 Rented RTX 5090 Inference Pilot — Architecture, Fleet Guardrails, ROI & Interface Inventory

- **Bead:** `wp-1j5.4` (P1, parent epic `wp-1j5`; superseded duplicate `wp-vvg.9` closed) · consult `wp-1j5.3` (@vesper, Mode-1 Inference Relay RFC)
- **Author:** Claude (Torin's tracked $0 local-basalt Research & Architecture Pup), 2026-12-22, branch `torin/wp-1j5-4-rented-5090-spec` (base `efd87e0`)
- **Review path:** joint @torin + @vesper opinions → Den Lead @sara → CEO (Dion) sign-off BEFORE any code or rental spend (bead acceptance; guardrails brg_e10764112f, brg_229cbde90a, brg_cc9ad2298e).
- **STRICT SCOPE:** design/research only. This document authorizes **zero** provisioning, **zero** cloud spend, **zero** code changes. Money is a CEO-only decision (CLAUDE.md §2).
- **Source note:** `docs/specs/mode1-pure-inference-relay-rfc.md` and `docs/strategy/compute-platform-and-coop-proposal.md` are **not on this branch** (`efd87e0`). The wp-1j5.3 bead reports the RFC delivered in @vesper's session (unmerged); the wp-1j5.1 bead reports the strategy proposal delivered in the main checkout. Mode-1 claims below are drawn from the wp-1j5.3 acceptance text and **must be reconciled against the actual RFC at review time**.

---

## 0. Executive summary

**Recommendation: Option B — build a minimal OpenAI-compatible "rented-basalt" adapter now, with a discipline seam that keeps every primitive upgrade-compatible with the Mode-1 Inference Relay (wp-1j5.3). Do NOT build the pilot on the unmerged RFC.**

1. **Architecture.** The Mode-1 Relay solves a different problem (multi-donor mesh: WireGuard/mTLS identity, prefix-aware consistent-hash KV routing, anti-Sybil canaries, non-cash credit ledger). The pilot is **one node, one tenant, one provider**. Reusing it directly means paying weeks of mesh infrastructure for a single pod, and the RFC is not merged on main. The minimal adapter reuses the machinery that already exists (`basalt_slots.py`, `fleet_planner.py`, spend guard, engine-swap drain pattern) and produces exactly the four primitives Mode-1 will need — node registry, budget ledger, health/preemption, telemetry attribution — under RFC-aligned names (§2.3 seam map).
2. **Fleet.** A second isolated inference-only node slots in as provider `rented-basalt` beside `local-basalt`: per-node 2 builders / 2 reviewers, **global 10-agent ceiling unchanged** (`fleet_planner.py:107`), local-first routing (rented node = overflow/parallelism), per-project opt-in trust (default deny), $20 hard budget + wall-clock auto-stop with drain/teardown, instant local fallback via the existing spillover chain.
3. **ROI — the honest picture.** At same-model cloud prices (`qwen4` on OpenRouter, $0.02/M in + $0.15/M out per `docs/specs/qwen4-openrouter-fallback-spec.md:6`), the observed 48h Pup cohort's token volume costs roughly **$0.10–0.15/hr** — a rented 5090 at $0.69–0.89/hr (ASSUMPTION, verify at Gate 0) is **5–9× more expensive per token**. The pilot is **not** cost-justified on token arithmetic. It is justified as (a) a **$20 strategic purchase** of the tenant-visible interface inventory that wp-1j5.3 and the Night-Shift Co-op require, (b) an **operations dress rehearsal** (budget guardrails, drain/teardown, telemetry) for the wp-1j5.2 managed-cloud fleet, and (c) a **throughput/uptime lever** only when local 4-slot saturation causes real queueing — which the matched-workload experiment must prove or disprove. $20 buys ≈ **22–29 burst hours** (community rate) — a burst budget, not a continuous one (§4.4).
4. **Decision ask.** CEO decides only: (i) repo-context egress to a third-party inference provider is acceptable for opted-in projects, (ii) the ≤$20 spend and account/key creation. Everything else is agent-executable after G0 verification passes.

---

## 1. Current-state baseline (facts, with receipts)

### 1.1 Local inference stack (what the rented node must mirror)

| Fact | Value | Receipt |
| --- | --- | --- |
| Primary engine | Basalt v0.9.0 serving `Qwen4-35B-A3B-NVFP4` on RTX 5090 32GB (Blackwell sm_120) | `scripts/start-basalt.ps1:1-12` |
| Local endpoint | `http://127.0.0.1:8085`, alias `qwen4-35b-a3b` | `providers.py:599`, `start-basalt.ps1:57,95` |
| Protocols | OpenAI (`/v1/chat/completions`, `/v1/models`) + native Anthropic (`/v1/messages`, `/v1/messages/count_tokens`) + `/health` on one port | `start-basalt.ps1:274-279`, `providers.py:601-603` |
| Launch parity flags | `--kv int8 --max-context 262144 --ple-io ram --max-running 4 --drafter dflash2 --allowed-host host.docker.internal` | `start-basalt.ps1:59-101,236-247` |
| Model footprint | wants ~28 GiB free VRAM; ple-io table locks 10.7 GiB system RAM | `start-basalt.ps1:141-172,83-85` |
| Engine catalog | `local-basalt` routes `basalt/<alias>`; discovery probe `/v1/models`, TTL 20s, timeout 1.5s, static fallback `('qwen4-35b-a3b',)` | `providers.py:636-641,683-784` |
| Second local engine | vLLM `127.0.0.1:8100`, 64k ctx, Scout tasks only | `providers.py:598`, `docs/wiki/Near-100-Uptime-at-Low-Cost.md:47` |
| Router | CCR `:3456` maps `local-basalt` → (Basalt, qwen4-35b-a3b); Anthropic-messages providers = {basalt, vllm, openrouter} | `ccr_manager.py:105-153,194` |
| URL resolution | single global env chain `WOLFEPACK_BASALT_URL` → `BASALT_BASE_URL` → `BASALT_URL` → `:8085` (Python + Go) | `providers.py:614-622`, `packages/howl/internal/config/config.go:22,716-722` |

### 1.2 Fleet guardrails today

| Guardrail | Value | Receipt |
| --- | --- | --- |
| Basalt concurrency | 4 total = **2 builders + 2 reviewers** (the "2B/2R" split); quality-mode recommendation 3/2/1 | `basalt_slots.py:125-133`, `fleet_planner.py:97-99` |
| Unsafe cap gate | 5..12 only via explicit `allow_unsafe_basalt_cap` | `fleet_planner.py:96-108` |
| **Global ceiling** | `max_total_active_agents = 10`; also `target_beta_cap = 3`, `max_total_seats = 20` | `fleet_planner.py:107,118-132` |
| Spillover | chain `helium → qwen4 → deepseek → glm`; builder policy default `queue`; reasons include cap-reached and engine-swap-draining | `basalt_slots.py:150-180`, `fleet_planner.py:111-127` |
| Reviewer routing | routine diffs → $0 local-basalt (--effort max) spilling to helium; **paid `glm-pro` ($0.12/task) reserved strictly for P0/security/auth/billing/migrations** | `fleet_planner.py:152-189` |
| Spend guard | per-platform daily/weekly USD caps (Claude $40/day, $200/wk; Codex $250/wk), 95% threshold, Alpha-gated auto Low-Spend switch | `server.py:623-626`, `providers.py:88`, `server.py:16361-16371` |
| Cost priors | per-Pup-task USD: local $0.00; qwen4 $0.012; deepseek $0.035; glm $0.025; glm-pro $0.12; default spillover $0.03 | `fleet_planner.py:155-166` |
| Drain pattern | engine-swap state machine: draining → swapping → target; drain timeout 120s; ready timeout 180s; probe 2s | `engine_swap.py:93-116` |
| Avg work unit | 0.65 hours per bead | `fleet_planner.py:191` |

### 1.3 Measured throughput baseline (48h live sprint cohort)

From `docs/wiki/Teaching-a-$0-RTX-5090-to-Punch-Above-Its-Weight.md:51-61` and `docs/wiki/Near-100-Uptime-at-Low-Cost.md:52-58` (`scripts/retro-audit.py --since 48h --model local-basalt`):

- **63 Pup runs** (40 done, 15 partial, 5 escalated-blocked, 3 stopped), **0.0% fatal crashes**, **$0.00 spent**.
- **$231.53 cloud-API displacement** claimed for the same tokens in 48h (= **$4.82/hr** blended frontier-rate basis — see §4.3 for what that basis actually means).
- Generation speed: **median 298.3 tok/s**, p90 448.9, peak 573.6.
- Typical run: median **54,942 output tokens**, median **200s wall-clock**, median 53.5% peak context.
- Retro #01 (8-run audit, ~400 tool calls): **99.75% edit precision** (399/400 clean); 90% of tool errors were harness allowlist friction, not model faults (`docs/specs/retro-01-qwen4-baseline.md`).

**Utilization reality check:** 63 runs × 200s median wall-clock ≈ 12,600 GPU-busy seconds over 172,800s (48h) ≈ **7% single-slot duty cycle** (~1.8% of the 4-slot aggregate). The local GPU was mostly idle in that cohort — the binding constraint was harness pacing and slot caps during active blocks, not sustained GPU capacity. Any pilot claim that "we need more GPU" must first show measured saturation (§5 saturation burst test).

---

## 2. Architecture recommendation

### 2.1 Option A — reuse the Mode-1 Inference Relay protocol (wp-1j5.3) directly

Build the pilot endpoint as a Mode-1 Relay node: stateless outbound-only mTLS WireGuard inference, prefix-aware consistent-hash routing, Whisper-Envelope power/cost caps, anti-Sybil integrity protocol, `.wolfepack/coop.yaml` strict opt-in (per wp-1j5.3 acceptance text).

| Pros | Cons |
| --- | --- |
| Zero rework later; protocol-aligned identity/trust from day one | **RFC not merged on main** (`efd87e0` lacks the file); building on it blocks the pilot on @vesper's review cycle |
| One trust story across pilot + guild/co-op | Scope mismatch: consistent-hash KV routing, anti-Sybil canaries and a credit ledger solve **multi-donor** problems; a single self-rented pod has 1 donor (= you) and no routing choice |
| Vesper-reviewed security design | WireGuard kernel module is typically unavailable on cloud GPU pods (community containers especially); userspace tunnels add a component the RFC doesn't cover |
| | Weeks of build cost cannot fit a $20 / burst-scale pilot; the RFC's 30-day closed-alpha telemetry schema is oversized for a 3-day experiment |

### 2.2 Option B — minimal OpenAI-compatible remote-Basalt adapter (RECOMMENDED)

A new provider `rented-basalt` (model route `rented-basalt/qwen4-35b-a3b`) that speaks the **same Basalt surface** the local node does (OpenAI + Anthropic-native + `/health`), reached over TLS (provider edge or tunnel), governed by the existing fleet machinery:

- **Data plane unchanged in shape:** the rented pod runs Basalt (or an approved parity fallback, §3.5) with the §1.1 flag set; WolfeDen/CCR/howl treat it as a second Basalt-class endpoint.
- **Routing:** local-first. `rented-basalt` receives work only when (a) local Basalt slots are full (overflow), or (b) an explicit `rented_node_policy: parallel` window is opened for saturation experiments, or (c) local GPU is down/draining (engine-swap or maintenance).
- **Cost identity:** unlike `local-basalt` ($0.00/task priors), `rented-basalt` carries a $/hr attribution into the pilot budget ledger (§3.6) — this is what makes ROI measurable instead of argued.
- **Upgrade seam:** every primitive is named and shaped so Mode-1 adoption is a config/transport change, not a rewrite (§2.3).

| Pros | Cons |
| --- | --- |
| Ships in days on existing machinery (`basalt_slots`, `fleet_planner`, spend guard, engine-swap drain) | Routing code is partially throwaway if Mode-1 later replaces it — mitigated by the seam |
| Fits the $20 burst budget and a 3-day experiment window | Two Basalt-class endpoints to keep in parity (§3.5) — an accepted, measured cost |
| Produces the **interface inventory** wp-1j5.3 needs, from a real tenant seat | Drift risk from RFC vocabulary — mitigated by the @vesper reconciliation memo (B9) |
| Zero dependency on an unmerged RFC | |

### 2.3 Upgrade seam map (pilot primitive → Mode-1 counterpart)

The adapter MUST be built so each pilot primitive maps 1:1 onto an RFC concept. Reconcile terminology with @vesper at review (B9); where the merged RFC differs, the RFC wins.

| Pilot primitive (Option B) | Mode-1 counterpart (wp-1j5.3) | Seam rule |
| --- | --- | --- |
| Node registry entry `{node_id, endpoint, trust.mode, envelope, health}` | Relay node descriptor / routing table entry | Ship the registry schema now; `trust.mode ∈ {api_key_bearer, mtls_wireguard}` from day one |
| Per-project opt-in flag + scoped keys | `.wolfepack/coop.yaml` strict opt-in contract | Default-deny everywhere; opt-in recorded per project, never per session |
| Budget ledger (`~/.wolfepack/rented-5090-pilot.json`) | Non-cash credit ledger / monthly kWh-$ cap (Whisper Envelope) | Ledger rows use RFC ledger vocabulary (accrual, cap, breach, drain, teardown) |
| Health probe + circuit breaker + local fallback | <2s owner preemption handoff / health gating | Probe cadence and preemption semantics documented as the single-node case of the RFC's handoff |
| Per-run telemetry attribution (`node_id`, tokens, $) | 30-day closed-alpha telemetry schema | Emit the pilot subset of the RFC schema fields now (sanitized, zero secrets) |
| Wall-clock + $ hard-stop, drain → teardown | Whisper Envelope caps + 1-click kill switch | Same state machine shape as `engine_swap.py` draining states |

### 2.4 Identity & trust protocol (pilot scope)

- **Data plane:** bearer API key per project scope over TLS 1.2+ (provider edge HTTPS, or private networking/tunnel if the provider offers it — inventory item CP-NETWORK, §7). Optional IP allowlist where supported. Key never in repo, Bead, PR, comment or memory (CLAUDE.md §18); stored in a git-ignored file or OS credential store; rotated at pilot teardown.
- **Control plane (provision/stop/teardown):** a **separate, account-level** credential held only by Dion/Torin — never dispatched to Pups. Any WolfeDen-facing control endpoint follows the §20 ops-API pattern: allow-list default-deny, bearer stored as SHA-256 list, constant-time compare, audit line per request, `"confirm": true` + logged reason for destructive ops, money-adjacent actions CLI-only.
- **Project trust (zero cross-project leakage):** `relay_opt_in: false` default per project; only opted-in projects may route to `rented-basalt`; per-project key + per-project ledger rows + audit of which project sent what when (sanitized). A Pup in a non-opted project can never resolve a `rented-basalt` model id.
- **Context egress disclosure:** inference prompts carry repo file content (cached-input tokens). Opting a project in = the CEO accepting that repo context transits a third-party provider. This is a §2 decision, stated plainly, decided once per project.

### 2.5 Pre-provisioning gates (all must pass, in order)

| Gate | Content | Spend | Decision owner |
| --- | --- | --- | --- |
| **G0-A Rate verification** | Live community + secure-cloud RTX 5090 hourly rates, storage $/GB-mo, egress, billing granularity, cold-start measurements recorded into the interface inventory (§7) | $0 | Pup/Alpha (web lookups) + Dion confirm |
| **G0-B Engine parity** | Basalt v0.9.0 **Linux** availability confirmed (local binary is windows-x64, `start-basalt.ps1:67`); NVFP4 + sm_120 + CUDA 13 parity; else document the approved fallback (§3.5) and its measured deltas | $0 | Pup + @vesper consult |
| **G0-C Data handling** | Provider ToS review: training-data use, retention, community-vs-secure trust, subprocessors; repo-context egress decision per opted-in project | $0 | **CEO** |
| **G0-D Account & keys** | Dion opens the account, creates/pastes data-plane + control-plane keys (§2 items — agents never handle the control key) | $0 | **CEO** |
| **G0-E Joint opinions + sign-off** | @torin + @vesper opinions on record; spec + inventory delivered to @sara; CEO greenlight | $0 | Torin/Vesper → Sara → CEO |
| **G1 Code complete, zero spend** | Adapter + guardrails merged (or PR-ready) with CI green, two reviewers + security reviewer (§6: secrets/TLS/ops surface), all tests against a **mock provider** — no real pod | $0 | Torin |
| **G2 Guardrail dry-run** | Budget ledger math, wall-clock auto-stop, drain→teardown simulated end-to-end against mocked provider API (and, if free-tier allows, one create→stop cycle with a CPU/no-GPU pod to prove billing stops) | ≤ $1 optional | Torin |
| **G3 Experiment pre-registration** | §5 thresholds frozen **before** any GPU spend; budget split published (≤ $8 experiment, ≥ $12 reserve) | $0 | Torin + Sara |

---

## 3. Multi-node routing & fleet guardrails

### 3.1 Endpoint routing — exact touchpoints

| File | Change (design only — no code in this PR) |
| --- | --- |
| `packages/wolfeden/providers.py` | Register provider `rented-basalt` + model route `rented-basalt/qwen4-35b-a3b` in `PROVIDER_MODELS` (mirror the `local-basalt` catalog entry at `providers.py:762-784`: `billing_source: "rented"`, `is_local: False`, `context_window: 262144`). Per-node URL resolution: new `get_basalt_base_url(node="local"|"rented")` reading `WOLFEPACK_RENTED_BASALT_URL` for the rented node; keep the existing global chain for local (`providers.py:614-622`). Discovery already accepts `base_url=` (`providers.py:683`) — reuse per node with separate caches (extend `_BASALT_DISCOVERY_CACHE` keyed by URL, `providers.py:636-641`). Add `rented-basalt` to `PROVIDER_ORDER` after `local-basalt` (`providers.py:97`). |
| `packages/wolfeden/ccr_manager.py` | Second provider entry beside `basalt` (`ccr_manager.py:105-153`) with the rented base URL; add `rented-basalt` to the Anthropic-messages provider set only if the parity check (§3.5) confirms `/v1/messages` + `/v1/messages/count_tokens` parity. |
| `packages/howl/internal/config/config.go` | `BasaltBaseURL()` chain gains a rented variant (`WOLFEPACK_RENTED_BASALT_URL`, `config.go:716-722`); `howl run --model rented-basalt/qwen4-35b-a3b` resolves to it; `howl doctor` probes the rented port/URL when configured (mirror `:8085`/`:8100` checks, `packages/howl/internal/cli/doctor.go:21`). |
| `packages/howl/internal/runner/basalt_telemetry.go` | Extend actual_model normalization (wp-vvg.6 pattern) to emit `rented-basalt/qwen4-35b-a3b` + `node_id` on every run (`basalt_telemetry.go:12`). |
| `packages/wolfeden/fleet_planner.py` | New policy keys (defaults in `DEFAULT_FLEET_POLICY`, `fleet_planner.py:118-132`): `rented_node_policy: "off"|"overflow"|"parallel"` (default **off**), `rented_basalt_pup_cap: 4`, `rented_basalt_builders: 2`, `rented_basalt_reviewers: 2`, `rented_budget_cap_usd: 20.0`, `rented_max_wall_hours: 24`. `compute_worker_split` (`fleet_planner.py:1046`) and `_evaluate_pack` (`fleet_planner.py:1299`) gain the rented node as a second pool; `MODEL_COST_USD_PER_PUP_TASK` gains a `rented-basalt` entry computed from the ledger's live $/task (§3.6), not a flat prior. |
| `packages/wolfeden/basalt_slots.py` | Separate slot namespace for the rented node (own slots dir under `SLOTS_DIRNAME` convention, `basalt_slots.py:158`), same role logic via `acquire_slot_detailed(..., role=...)` (`basalt_slots.py:1783-1843`) with the rented caps; new spillover reasons `rented_basalt_cap_reached`, `rented_node_unhealthy`, `rented_budget_exhausted` alongside `basalt_slots.py:166-180`. |
| `packages/wolfeden/server.py` + new module | **Monolith Freeze (§22):** all new HTTP routes (`/api/rented-node/*`: status, budget ledger, drain, teardown, kill-switch) live in a new `packages/wolfeden/rented_node_lifecycle.py` domain module; `server.py` gets only 2–5-line delegations. Verify with `python scripts/check-monolith-freeze.py --strict`. Spend-guard integration reuses `_compute_spend_guard` (`server.py:16361`) and `_compute_workload_guard` (`server.py:17008`) — the 10-agent ceiling is **not** raised by a second node. |

**Routing decision order (design):** 1) project not opted in → never rented; 2) `rented_node_policy == off` → never rented; 3) local Basalt slot free → local; 4) local full → rented if healthy + budget remains + `overflow`; 5) rented unhealthy/exhausted → existing spillover chain `helium → qwen4 → deepseek → glm` (`basalt_slots.py:152`) or `queue` per `builder_spillover_policy` (`fleet_planner.py:123`); 6) `parallel` window → round-robin across both nodes within per-node caps.

### 3.2 Per-node 2B/2R split & global ceiling

- Each node independently enforces **2 builders + 2 reviewers** (`basalt_slots.py:127-129` semantics) within its own 4-slot pool; quality-mode recommendations (3/2/1) apply per node too.
- The **global 10-agent ceiling is unchanged** (`max_total_active_agents`, `fleet_planner.py:107,122`): the rented node adds capacity *inside* the existing envelope, it does not enlarge it. `target_beta_cap = 3` and `max_total_seats = 20` likewise unchanged.
- The unsafe-cap gate (`allow_unsafe_basalt_cap`, `fleet_planner.py:108,135`) applies per node identically.

### 3.3 Opt-in project trust (zero cross-project leakage)

Default-deny `relay_opt_in` per project (§2.4). Enforcement points: model-id resolution (a non-opted project cannot resolve `rented-basalt/*`), routing decision order step 1, per-project ledger rows, and the audit line per dispatch. No shared filesystem, no shared slot files across projects; isolation is logical (keys + policy + audit) on a single pod — acceptable because the pod is single-tenant by construction.

### 3.4 Secrets & TLS

- Data-plane key: per-project scope, git-ignored file/credential store, env injection at dispatch only, rotated at teardown, never logged (audit lines carry a key *fingerprint*, never the key — §20 pattern).
- Control-plane credential: human-held only (G0-D); any ops endpoint follows §20 (allow-list default deny, SHA-256 token storage, constant-time compare, rate limit, audit line, `confirm: true` for destructive, dry_run offered, cross-instance cooldown).
- Transport: TLS 1.2+ minimum. Preferred order: provider private network → authenticated tunnel (userspace WireGuard/Tailscale-class, since kernel WG is usually unavailable in pods — inventory item) → provider edge HTTPS with strong key + IP allowlist where supported. The inventory (§7) records which path the chosen provider actually offers.
- Every PR touching these surfaces gets the **top-tier security reviewer** (§6/§20) and a re-check after fixes.

### 3.5 Model / quant / KV-cache parity

Parity target = the local launch profile (`start-basalt.ps1:236-247`): same weights (`Qwen4-35B-A3B-NVFP4`), `--kv int8`, `--max-context 262144`, `--max-running 4`, `--drafter dflash2`, `--ple-io ram|direct`, same alias.

**Critical open risk (G0-B):** the local Basalt binary is **Windows x64**; cloud GPU pods are essentially always Linux. If Basalt v0.9.0 has no Linux build, or NVFP4/sm_120 behaves differently there, the fallback ladder is:

1. **Basalt Linux** (if it exists) — full parity, preferred.
2. **vLLM serving the same Qwen4-35B-A3B weights** on Blackwell (the stack already runs vLLM locally for Scouts) — engine differs: no dflash2 drafter / ple prompt-lookup, KV format per vLLM defaults, Anthropic surface via vLLM's compatibility router (verify `/v1/messages` + `count_tokens`). Expected deltas: lower tok/s, different cache behavior — **must be measured, not assumed** (§5).
3. **No-go:** if neither reaches the quality thresholds (§5.3), stop; the inventory still ships (it was the strategic purchase).

Parity is verified by the canary suite (§5.2) before any real workload runs on the node.

### 3.6 $20 hard budget, wall-clock auto-stop, drain & teardown

- **Ledger:** `~/.wolfepack/rented-5090-pilot.json` — `{node_id, provider, started_at, hard_cap_usd: 20.0, max_wall_hours, accrued_usd, rate_usd_per_hr_assumed, state: idle|running|draining|stopped|terminated, rows[]}`. Every dispatch appends an attribution row (node, project, run_id, tokens, est. cost). Accrual = provider usage API polling (60s while running) blended with a local per-second estimator as the fast path; the **local estimator trips first** (conservative), the API confirms.
- **Two-line enforcement:** (1) in-process guard — any dispatch checks `accrued < hard_cap` and `wall_clock < max_wall_hours`; (2) an independent scheduled check via **`/api/schedules`** (Standing Rule: no in-process schedule loops; exit idle) that polls the ledger and, on breach, opens the circuit and terminates. Provider-side spend alarm/budget cap where supported (inventory item CP-PRICING) is the third line, never the first.
- **Auto-stop sequence (reuses the engine-swap drain shape, `engine_swap.py:93-116`):** `T-30min` or cap-at-90% → state `draining`: circuit opens (no new dispatch), running Pups get the drain window (default 120s, `DEFAULT_DRAIN_TIMEOUT_S` parity), unfinished work re-queues to local/chain → state `stopped` (pod stop; GPU billing halts, storage may continue — inventory CP-STOP-SEMANTICS decides stop-vs-terminate for warm-volume reuse) → teardown checklist: rotate/invalidate data-plane key, close ledger with final accrual, write retro note, record actuals into the inventory file.
- **Kill switch:** one endpoint/CLI call → immediate drain+terminate (§20 destructive-op pattern: `confirm: true`, logged reason, audit line).

### 3.7 Health checks & instant local fallback

- Probe `/health` + `/v1/models` every 30s while running and before every dispatch (existing discovery pattern: 1.5s timeout, TTL cache — `providers.py:636-639`); 3 consecutive failures → circuit open.
- Fallback is **instant by construction**: local-first routing means the rented node is never load-bearing for correctness; an open circuit simply returns work to the local pool/queue/chain (§3.1 step 5). Engine-swap draining on the local side already produces `local_engine_swap_draining` spillover (`basalt_slots.py:172`) — the rented node absorbs that traffic by design.
- Cockpit exposure: node health + budget burn as a row in the Visual Tasks & Health Cockpit (`GET /api/cockpit/health` pattern), folded into healthy/attention/degraded/critical.

### 3.8 Telemetry attribution

- Per-run: `node_id`, `actual_model` normalized (`rented-basalt/qwen4-35b-a3b`), tokens in/out/cached, wall-clock, turn count, terminal subtype — into `packages/packrun/runs/*.meta.json` + `*.events.jsonl` (the Retro #01 receipt format) and `/api/sessions`.
- Per-task cost: ledger rows attribute estimated $ to project + run; `scripts/retro-audit.py` gains a `--model rented-basalt` cohort so the pilot produces the **same receipt shape** as the $0 local cohorts — that comparability is the point of the experiment.
- Known telemetry traps to avoid (Retro #01 §3): never trust `total_cost_usd` for local-class runs; fix nesting before reporting; no cached-token double counting.

---

## 4. Pricing, storage/egress & ROI model

### 4.1 Rate assumptions (ALL verify at G0-A — training-era knowledge, WebSearch was unavailable to this Pup; the dispatching Alpha or Dion must confirm live numbers before any gate passes)

| Item | Assumption band | Basis |
| --- | --- | --- |
| RTX 5090 32GB, community cloud (e.g., RunPod Community) | **$0.59–0.99/hr**, plan on $0.69–0.89 | 5090-era launch pricing knowledge; marketplace volatility |
| RTX 5090, secure cloud / attested (e.g., RunPod Secure) | **$0.89–1.29/hr** | Same |
| Budget marketplace alternative (e.g., Vast.ai) | $0.45–0.85/hr, higher variance | Same |
| Volume storage | ~$0.10/GB-month | RunPod-era knowledge |
| Egress | $0–0.10/GB; pilot payload is tiny (token streams + diffs, ≪1GB/task) | Verify |
| Billing granularity | per-second while running; stopped pods generally stop GPU billing (verify per provider); terminated pods release everything | Verify — drives stop-vs-terminate policy (§3.6) |
| Cold start | pod boot 30–90s; image pull 2–10min (10–20GB); model load from warm volume 1–3min; cold registry path 5–15min (~20GB NVFP4 weights, size verify) | Verify per provider |
| CUDA/runtime | CUDA 13-generation image with Blackwell sm_120 support (matches local cuBLAS 13 requirement, `start-basalt.ps1:174-197`) | Verify |
| Local electricity (context only) | 5090 TGP 575W; ~400W average inference draw; $0.15–0.30/kWh → **$1.4–2.9/day** 24/7 marginal | Dion to confirm rate; sunk cost for this pilot |

### 4.2 What $20 buys

| Scenario | Hours affordable @ $0.69 | @ $0.89 | @ $1.19 (secure) |
| --- | --- | --- | --- |
| Hourly burst (4 × 2h) | 8h ≈ $5.5 | 8h ≈ $7.1 | 8h ≈ $9.5 |
| 8h/day × 3 days | 24h ≈ $16.6 | 24h ≈ $21.4 ❌ over | 24h ≈ $28.6 ❌ over |
| 24/7 continuous | 28.9h ≈ **$20 = 0.7 days** ❌ | 22.5h ❌ | 16.8h ❌ |

Plus storage if a warm volume is kept: ~50GB × $0.10/GB-mo ≈ $5/mo ≈ **$0.50 per 3-day pilot** (assumption). **Conclusion: $20 is a burst budget.** Continuous operation is a post-pilot steady-state decision at ~$17–21/day, i.e., ~$500–640/mo — far outside this pilot and a different business case (compare wp-1j5.2's H200 fleet model, not this one).

### 4.3 Cloud-API displacement — three bases, stated honestly

| Basis | Rate | 48h cohort equivalent | Verdict for the pilot |
| --- | --- | --- | --- |
| **B1 — published blended figure** | "$231.53 avoided in 48h" (wiki/retro) = $4.82/hr | 63 runs | Overstates the true alternative: it prices the cohort at frontier-blended rates, but Pup-class work would actually spill to the **budget chain**, not frontier APIs. Use for narrative only. |
| **B2 — same-model budget chain (the real counterfactual)** | `qwen4` = OpenRouter $0.02/M in + $0.15/M out (`qwen4-openrouter-fallback-spec.md:6`); fleet prior $0.012/task (`fleet_planner.py:161`) | Cohort token volumes (≈30M+ in, 3.5M out per 48h, retro table scaled) ≈ **$5–8/48h ≈ $0.10–0.17/hr** | A rented 5090 at $0.69–0.89/hr is **4–9× the token price** of doing the same work on the API. **Loses on pure arithmetic** unless utilization is near-zero-queue and the value is velocity/uptime, not $/token. |
| **B3 — mandatory paid reviews (excluded by design)** | `glm-pro` $0.12/task, reserved strictly for P0/security/auth/billing/migrations (`fleet_planner.py:152-189`) | n/a | **Excluded from displacement math per bead acceptance.** The rented node never touches this tier; security reviews stay paid and on glm-pro regardless of the pilot. |

### 4.4 Break-even & sensitivity (parametric — plug verified rates at G0-A)

Let `R` = rented $/hr, `T` = tasks/hr actually served on the node, `C_api` = displaced budget-chain $/task (B2 ≈ $0.012–0.08), `V_queue` = value of avoided queue wait.

- **Token-cost break-even:** rental wins iff `R < T × C_api`. At `C_api = $0.03/task` (mid B2), that needs `T > 23 tasks/hr` at R=$0.69 — **unreachable** (local cohort ran ~1.3 tasks/hr *per slot* at 200s median wall-clock; 4 saturated slots ≈ 60–70 tasks/hr only in a synthetic burst, and real work queues on harness pacing, not GPU).
- **Velocity/queue break-even:** rental wins iff the marginal task's queue wait × engineering value > its amortized share of `R`. With `DEFAULT_AVG_HOURS_PER_BEAD = 0.65` (`fleet_planner.py:191`), one saturated rented slot unblocks ≈1.5 beads/hr; at R=$0.69 that is $0.46/slot-hr all-in vs $0.03 API — the premium buys **wall-clock, not dollars**.
- **Uptime break-even:** local GPU unavailable (desktop off, engine swap drain, maintenance, OOM — cf. wp-vvg.4 vLLM OOM bug) → rented node keeps the Pup lane alive. Value = avoided stall hours; at 7% baseline duty (§1.3) stalls are rare but non-zero.
- **Sensitivity:** every +$0.10/hr on R adds ~$2.4/day at 24h or ~$0.8 per 8h burst day; storage/egress are noise (<$1/pilot). The dominant uncertainty is **rate** and **achieved utilization T**, both measured at G0-A and §5.

### 4.5 Strategic ROI (the actual justification)

1. **Interface inventory (§7)** — wp-1j5.3's Relay design and any future donor-coop onboarding need a verified, tenant-visible picture of what a GPU cloud actually exposes. $20 buys a real seat at that table; doing it from docs alone leaves the "observed" column empty.
2. **Operations dress rehearsal** — budget ledger, auto-stop, drain/teardown, per-run cost attribution, circuit-breaker fallback: the exact machinery wp-1j5.2's managed cloud Pup fleet and the Night-Shift Co-op donor daemon need, proven at $20 scale before H200 scale.
3. **Provider relationship & negotiation data** — measured cold-starts, real rates, real failure modes feed the wp-1j5.1 business proposal's compute-economics sections.
4. **Option value** — if the experiment shows saturation-driven queueing is real, a steady-state overflow node becomes a cheap, CEO-approve-able line item; if not, the pilot closes with knowledge and a No-Go, having spent ≤$20.

---

## 5. Matched-workload experiment & quality thresholds (pre-register at G3, freeze before spend)

### 5.1 Protocol

1. **Cohort:** 8–12 tightly-scoped beads (`task`/`quick_fix` class per `WORK_SIZE_DEFAULTS`, `fleet_planner.py:142-148`), paired: identical brief + identical base commit, run once on `local-basalt`, once on `rented-basalt/qwen4-35b-a3b`, in separate worktrees. Exclude anything in the glm-pro tier (§4.3 B3).
2. **Saturation burst:** one window dispatching 8–10 concurrent Pups (above the 4-slot local cap) to measure queue-wait local-vs-rented-overflow directly — this is the test of the §4.4 velocity claim.
3. **Instrumentation:** retro-audit receipt per run (wall-clock, turns, tool calls/errors, edit precision, TTFT, tok/s p50/p90, cached-vs-fresh input ratio, terminal subtype, ledger $ attribution). Budget split: ≤$8 experiment, ≥$12 reserve.

### 5.2 Canary suite (parity gate, runs before real workloads)

Fixed ~20-prompt set: tool-use patterns, 64k+ long context, structured JSON output, Anthropic `/v1/messages` shape (CCR/howl depend on it — `ccr_manager.py:194`), streaming + mid-stream cancellation, error/overload responses. Pass = byte/semantic parity with local within tolerance, and `/v1/messages/count_tokens` parity if the Anthropic surface is required.

### 5.3 Pass thresholds (rented node must meet ALL)

| Metric | Threshold | Baseline |
| --- | --- | --- |
| Edit precision | ≥ 99% | 99.75% local (Retro #01) |
| Done+partial rate | ≥ local cohort rate | 55/63 ≈ 87% (48h cohort) |
| Gen speed | ≥ 80% of local median (≥ ~238 tok/s) | 298.3 median |
| TTFT p50 | ≤ 2× local | measure |
| Parity canaries | 100% pass (§5.2) | n/a |
| Budget guardrail | 0 breaches; auto-stop fired correctly in dry-run | n/a |
| Crash rate | 0% fatal | 0/63 local |
| Cost per completed task | recorded; compared against B2 in the Go/No-Go report | $0.012–0.08 API |

Any threshold miss → No-Go for scaling; the inventory + telemetry deliverables still land.

---

## 6. Go / No-Go decision matrix

| # | Criterion | GO requires | NO-GO trigger | Decides |
| --- | --- | --- | --- | --- |
| 1 | G0 verification | Rates ≤ $0.99/hr community (else secure-cloud math re-done); Basalt Linux or approved fallback; provider data policy acceptable | Rate > assumption +25%; no parity-capable engine; provider refuses no-training/retention terms | Pup report → Torin |
| 2 | Context egress | CEO accepts repo-context transit for opted-in projects (§2.4) | CEO declines → **inventory-only continuation, zero spend** | **CEO** |
| 3 | Code & security | G1 merged/PR-ready: CI green, 2 reviewers + security reviewer must-fixes closed, Monolith Freeze check passes | Any unresolved must-fix | Torin |
| 4 | Guardrails | G2 dry-run: ledger math exact, auto-stop + drain + teardown proven, kill-switch works | Any breach or unverifiable stop path | Torin |
| 5 | Experiment quality | §5.3 all-pass | Any threshold miss | Torin + Sara |
| 6 | Economics | Cost-per-task ≤ B2 **or** CEO explicitly accepts the velocity/strategic premium | Neither | **CEO** |
| 7 | Budget | Total pilot spend ≤ $20 incl. storage/egress | Any breach (should be impossible per §3.6) | Ledger, auto |

**Partial-GO paths:** (a) inventory-only if provisioning blocks; (b) extend pilot ≤$20 more only with a fresh CEO yes (no implicit top-ups); (c) fold findings into wp-1j5.3 RFC + wp-1j5.2 unit economics instead of scaling the node.

---

## 7. Reproducible tenant-visible interface inventory (brg_cc9ad2298e → feeds wp-1j5.3)

### 7.1 Deliverable shape

One YAML file per provider — `docs/specs/inventory/<provider>-<gpu>.yaml` (e.g., `runpod-rtx5090.yaml`) — filled by a **repeatable probe protocol**: every field carries `status: documented | observed | inferred | unverified`, an `evidence` value (doc URL, or the exact sanitized command + output date), and `verified_by/verified_at`. Reproducibility rule: any field marked `observed` must be re-observable by one documented command; anything inferred from marketing pages stays `documented` until probed. Zero secrets, zero tenant identifiers, sanitized outputs only. A future `scripts/relay-inventory-probe.py` (Bead B1) should emit the skeleton automatically so the second provider costs minutes, not hours.

### 7.2 Template (field checklist — this IS the deliverable structure wp-1j5.3 consumes)

```yaml
# docs/specs/inventory/<provider>-<gpu>.yaml
provider: <name>            # e.g. runpod | vast | lambda | paperspace
gpu: RTX 5090 32GB (Blackwell sm_120)
pilot_context: wp-1j5.4 -> wp-1j5.3 Mode-1 relay stepping stone
verified_by: <session>
verified_at: <ISO date>

control_plane:
  auth:            {mechanism, key_scopes, rotation_procedure, service_accounts, tenant_visible}
  provision:       {api_endpoint, pod_create_params, gpu_type_query, image_templates,
                    cold_start_observed_s, region_availability}
  stop_terminate:  {stop_semantics, terminate_semantics, billing_stop_point,
                    data_retention_after_stop, restart_warmth}
  image_template:  {custom_template_build, base_images, registry_push, prebaked_options}
  volume_storage:  {pricing_per_gb_month, mount_path, size_limits, persistence_across_stop,
                    snapshot_support}
  network:         {public_ip, private_networking_type, wireguard_or_tailscale_available,
                    tcp_proxy, exposed_ports, tls_termination_point, ip_allowlist,
                    inbound_auth_options}
  identity:        {org_project_isolation, member_roles, api_key_roles, audit_log_availability}
  api_sdk_lifecycle: {rest_vs_graphql, rate_limits, idempotency_keys, pod_state_machine,
                      webhooks, sdk_languages}
  pricing_usage:   {hourly_rate_community, hourly_rate_secure, billing_granularity,
                    usage_api, cost_export, budget_alarm_support, storage_pricing,
                    egress_pricing, spot_or_interruptible_options}

data_plane:
  openai_compat_routes: {chat_completions, models, embeddings, completions}
  anthropic_native:     {messages, count_tokens, parity_with_local_basalt}
  streaming:            {sse_support, cancellation_semantics, client_disconnect_aborts}
  error_codes:          {rate_limit_shape, overload_shape, auth_failure, mapping_to_harness}
  model_metadata:       {models_schema, alias_handling, context_window_reporting}
  limits:               {max_context, max_tokens, concurrency, request_timeout,
                         payload_size, keepalive}
  engine_schema:        {basalt_flags_parity: kv_format, max_context, max_running,
                         drafter, ple_io, resident_budget; or fallback_engine_deltas}

request_path_topology:
  client:      {howl|packrun|claude_cli -> CCR :3456 -> endpoint}
  tunnel:      {provider_edge -> pod path, tls hops, any userspace WG/tailnet}
  proxy:       {in-pod nginx/ingress presence, headers rewritten}
  router:      {basalt v0.9.0 multi-model router vs single-model serve}
  runtime:     {cuda_version, cublas_version, driver, os_image}
  gpu:         {model, vram_gb, sm_arch, measured_utilization_source}
  cache:       {kv_cache_format, prefix_cache_behavior_observed, ple_io_table_location,
                cold_vs_warm_ttft}

observability:
  logs:        {console_api, ssh_access, log_persistence_across_stop, redaction}
  metrics:     {gpu_util, vram, tokens_per_s_exposed, prometheus_or_not}
  health:      {health_endpoint_parity, probe_latency}

billing_attribution:
  cost_fields: {gpu_hours, storage, egress, snapshot, taxes}
  usage_export: {api_or_csv, granularity, lag}
  pilot_ledger_mapping: {field -> rented-5090-pilot.json row mapping}
```

### 7.3 Pre-populated hypotheses for the first probe (RunPod-shaped; every row is `inferred` until G0-A marks it `observed`)

| Area | Hypothesis to verify | Why it matters to the spec |
| --- | --- | --- |
| CP-PRICING | Community 5090 ≈ $0.69–0.89/hr; secure higher; per-second billing; usage API exists; budget alarm maybe absent | §4.2 hours affordable; §3.6 enforcement lines |
| CP-STOP | Stop halts GPU billing, keeps volume; terminate releases all | Warm-volume burst economics (§3.6, §4.2) |
| CP-NETWORK | Public pod URL w/ TLS; private networking or TCP proxy; kernel WireGuard unavailable in container → userspace tunnel needed | §2.4/§3.4 transport choice; Mode-1 seam feasibility |
| CP-VOLUME | ~$0.10/GB-mo; ~50GB volume holds image+weights ≈ $0.50/3-day pilot | §4.2 storage line |
| DP-ANTHROPIC | vLLM/Basalt-on-Linux `/v1/messages` + `count_tokens` parity | §3.5 parity ladder; CCR compatibility |
| DP-LIMITS | Context/concurrency ceilings of the pod's engine vs local 262144/4 | §3.2 caps; §5 canaries |
| RP-TOPOLOGY | client → provider edge → pod → engine → GPU; measure each hop's latency + cold TTFT | §1.1 parity; §5 metrics |
| OB-HEALTH | `/health` parity; log persistence across stop | §3.7 probe design |
| BILL-ATTRIB | usage API fields map onto the pilot ledger rows | §3.6 accrual |

### 7.4 Execution protocol (reproducible)

1. Skeleton generated (B1 script) → 2. documented pass: read provider docs/pricing pages, fill `documented` rows with URLs → 3. observed pass: one sanitized command per row (API calls, a create/stop cycle if G2 allows, canary requests), fill `observed` with command + date → 4. diff vs local Basalt (§1.1/§3.5) → 5. hand `inferred`/`unverified` list to @vesper as wp-1j5.3 input; anything Mode-1's design assumes but the provider cannot deliver becomes an RFC risk note.

---

## 8. Phased implementation bead breakdown (estimates for @torin + @vesper review; Den Lead/CEO sign-off)

Model tiers per CLAUDE.md §15; review cases per §6. **No bead provisions anything or spends money** — B8 is the only spend bead and it is CEO-gated (G0-D/G3).

| # | Bead (proposed) | Scope / files | Est. | Tier | Review case | Deps | Risk |
| --- | --- | --- | --- | --- | --- | --- | --- |
| B1 | Interface-inventory probe skeleton + RunPod pass | `scripts/relay-inventory-probe.py`, `docs/specs/inventory/runpod-rtx5090.yaml` | 0.5d | Sonnet med | 1 reviewer (docs) | G0-A | Low |
| B2 | Rate & parity verification report (G0-A/B/C evidence) | inventory file + short report; web verification | 0.5d | Sonnet high | 1 reviewer | — | Medium: Basalt-Linux may not exist → fallback ladder decision |
| B3 | Node abstraction + `rented-basalt` routing | `providers.py`, `ccr_manager.py`, `packages/howl/internal/config/config.go`, `basalt_telemetry.go` | 1d | Sonnet high | 2 reviewers + **security** (secrets/TLS surface) | B2 | Medium |
| B4 | Per-node slot accounting + fleet policy keys | `basalt_slots.py`, `fleet_planner.py` (+tests) | 1d | Sonnet high | 2 reviewers | B3 | Medium: cap semantics must not loosen the global 10 ceiling |
| B5 | Budget ledger + auto-stop + drain/teardown + kill-switch | new `rented_node_lifecycle.py` + thin `server.py` delegations + `/api/schedules` check; Monolith Freeze verify | 1.5d | Sonnet high (Opus med if §20 audit surface grows) | 2 reviewers + **security** | B4 | High: money-adjacent; breach = pilot failure |
| B6 | Health probe, circuit breaker, instant local fallback | `providers.py` discovery per node, spillover reasons, cockpit row | 0.5–1d | Sonnet med | 1 reviewer | B4 | Low |
| B7 | Telemetry attribution + retro-audit cohort + budget row | `basalt_telemetry.go`, `scripts/retro-audit.py`, cockpit/spend-guard surfaces | 1d | Sonnet med | 1 reviewer | B3,B5 | Low: reuse Retro #01 receipt shape |
| B8 | **Pilot run + matched-workload experiment + Go/No-Go report** | §5 protocol, ≤$20 ledger, report to @sara | 0.5d wall + spend | Pup (exec) + Torin (verify) | n/a (report) | G0–G3 all passed, **CEO spend approval** | High: the only money bead |
| B9 | Mode-1 seam reconciliation memo → @vesper (wp-1j5.3) | seam map (§2.3) vs merged RFC text; delta list + RFC risk notes | 0.5d | Sonnet med | 1 reviewer | B1,B2 | Low |

**Round cost:** B1–B7, B9 ≈ $0 model spend (local-basalt/Sonnet-class Pup work on subscriptions); B8 ≤ $20 GPU + negligible storage. **Total worst case: ≤ $21.** Schedule: B1/B2 parallel (1d) → B3/B4 (2d) → B5/B6/B7 (2–3d, partially parallel) → G3 freeze → B8 (1d wall) → report. Pilot end-to-end ≈ **1.5–2 weeks** of fleet time, well inside the wp-1j5.3 RFC review cycle.

---

## 9. Risks & open questions

| # | Risk / question | Severity | Mitigation / owner |
| --- | --- | --- | --- |
| R1 | **Basalt has no Linux build** → parity falls to vLLM with measured deltas (no dflash2/ple, KV format, Anthropic surface) | Critical (blocks G0-B) | B2 verifies first; §3.5 ladder; canary suite decides |
| R2 | Rate assumptions stale by provisioning day (market moved; WebSearch unavailable to this Pup) | High | G0-A live verification is a hard gate; parametric §4.4 re-runs on real numbers |
| R3 | Repo-context egress unacceptable to CEO or to a project | High (kills spend, not inventory) | §2.4 per-project opt-in; partial-GO path (a) |
| R4 | Budget breach via provider billing lag | Medium | §3.6 three enforcement lines; conservative local estimator trips first |
| R5 | Saturation never materializes (7% duty baseline, §1.3) → velocity claim unproven | Medium | §5.1 burst test measures it honestly; No-Go is a valid outcome |
| R6 | Community-pod reliability (preemption, storage hiccups) | Medium | Health/circuit-breaker (§3.7); secure-cloud tier as priced alternative |
| R7 | Seam drift from the Mode-1 RFC (unmerged, vocabulary may shift) | Medium | B9 reconciliation memo; RFC wins on conflict |
| R8 | Review load: secrets/TLS/ops surfaces trigger §6 two-reviewer + security rules | Low (cost, not risk) | B3/B5 scoped for it; briefs pre-armed |
| Q1 | Does @vesper's merged RFC rename any seam primitives (§2.3)? | — | B9 |
| Q2 | Stop-vs-terminate default for burst reuse (warm volume vs zero residual storage)? | — | G0-A inventory evidence |
| Q3 | Dion's electricity rate for the local-marginal-cost column (§4.1)? | — | One line in G0 report |

---

## 10. References

- Beads: `wp-1j5.4` (this spec), `wp-1j5.3` (Mode-1 RFC, @vesper), `wp-1j5.1` (business proposal, closed), `wp-1j5.2` (managed cloud fleet unit economics), `wp-vvg` / `wp-vvg.1/.2/.6/.9` (engine presets, swap orchestrator, telemetry normalization, duplicate spec bead), guardrail refs brg_e10764112f / brg_229cbde90a / brg_cc9ad2298e (not resolvable in this bead store — bead text of wp-1j5.4 is authoritative).
- Code: `packages/wolfeden/providers.py`, `basalt_slots.py`, `fleet_planner.py`, `ccr_manager.py`, `engine_swap.py`, `server.py`, `packages/howl/internal/config/config.go`, `packages/howl/internal/runner/basalt_telemetry.go`, `scripts/start-basalt.ps1`.
- Docs: `docs/specs/retro-01-qwen4-baseline.md`, `docs/wiki/Teaching-a-$0-RTX-5090-to-Punch-Above-Its-Weight.md`, `docs/wiki/Near-100-Uptime-at-Low-Cost.md`, `docs/specs/qwen4-openrouter-fallback-spec.md`.
- Rules: CLAUDE.md §2 (CEO-only money), §6 (review cases), §15 (model tiers), §18 (never), §20 (ops API), §22 (Monolith Freeze).
---

## Joint Sign-Off Opinions (Pre-Implementation Review for Den Lead & CEO)

### `@vesper` (Owner, `wp-1j5.3` Mode-1 Pure Inference Relay & `wp-1j5.2` Cloud Unit Economics)
- **Verdict: CONDITIONAL GO (burst / protocol validation only — NOT continuous rental)** once `@sara` and Dion approve this spec and the pre-provisioning Gate-0 checklist.
- **Adapter with Zero Throwaway Code:** Build a thin OpenAI-compatible remote-Basalt adapter locked to `RFC-001`'s fail-closed L7 allowlist (`POST /v1/chat/completions`, `GET /v1/models`, `GET /health` only — `G0-R1`), sticky `X-WP-Session-Key` and `X-WP-Prefix-Key` headers (§2.3), fail-closed local pre-egress secret scrubbing (`G0-R3`), and metadata-only `coop-telemetry.jsonl` logging (§5.2) so WireGuard + mTLS can drop underneath later without touching `howl` routing or `2B/2R` scheduling.
- **Security & Three-Layer $20 Kill-Switch:** Hard-block `human_only`, private commercial repos, and `P0`/security reviews (strictly opt-in public/non-sensitive repos only, zero disk retention, zero repo checkouts/shell tools on pod). Enforce: (1) prepaid wallet with exactly **$20** (auto-recharge OFF), (2) pod + controller wall-clock TTL and 15m idle auto-kill, and (3) client-side breaker halting dispatches at **$18 (90%)** plus a pre-tested 1-command drain/destroy/revoke/zero-storage teardown gate.
- **Quantitative GO Criteria (matched 15–20 Pup workload):** `>= 90%` KV-cache prefix hit rate over 30–80 turns, `>= 95%` completion/quality parity (zero corrupted tool calls), cancel/drain slot release `<= 2.0s` (`G0-R5`), `0` secret-scrubber leaks, spend `<= $20.00`, effective cost `<= $0.25/Pup-hr`.
- **Hard NO-GO / STOP Triggers:** Proxy breaks SSE/cancel cleanup (`> 5s` slot hang), WAN prefix hit `< 80%`, realized cost `> $0.45/Pup-hr`, or any opt-in/scrubber failure.

### `@torin` (Lead Alpha, `#wolfepack`)
- **Verdict: CONDITIONAL GO (strictly $20 bounded protocol + interface-inventory pilot; zero code or rental spend until CEO approval).**
- **Engineering Alignment:** Strongly endorse **Option B** (minimal remote-Basalt adapter implementing `RFC-001`'s L7/header/scrubber/telemetry contract) rather than building full `wolfepack-coopd` WireGuard/mTLS before empirically measuring WAN KV-cache hit rates and provider cancel-release latency.
- **Pre-Provisioning Gates:** Before spending $1: (1) verify live RunPod RTX 5090 pricing/storage/egress rates at Gate `G0-A`, (2) land the small phased adapter + pre-egress scrubber + 3-layer $20 breaker Beads with hermetic tests and tiered `glm-pro` security review on the egress boundary, and (3) pre-test the 1-command teardown script.
- **Strategic Value:** Even if continuous 5090 rental loses on steady-state economics vs. local hardware or H200 co-op (`wp-1j5.2`), $20 buys 18–28 GPU-hours of empirical multi-node `howl` routing, WAN prefix-cache telemetry, and a complete tenant-visible interface inventory (`brg_cc9ad2298e`) that directly de-risks `wp-1j5.3`.
