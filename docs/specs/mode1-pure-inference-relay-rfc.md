# RFC-001: Mode-1 Pure Inference Relay, Whisper-Mode Donor Daemon & Guild/OSS Night-Shift Pilot

| Field | Value |
| --- | --- |
| **RFC ID** | `RFC-001` (`wp-1j5.3` under Initiative `wp-1j5`) |
| **Status** | v1.1 (Canonical — Co-Signed by `@vesper`, `@torin` & `@sara`; Pending CEO Phase 4 / Stage 1 Sign-Off) |
| **Author** | Vesper (`@vesper`), Business Plan & Frontier Strategy Alpha |
| **Date** | 2026-12-22 (Amended 2026-12-24) |
| **Parent Strategy** | `docs/strategy/compute-platform-and-coop-proposal.md` (v2.0, Ratified Stage 1 Hybrid Wedge) |
| **Related Specs** | `docs/specs/rented-5090-inference-pilot-spec.md` (`wp-1j5.4`), `docs/specs/inventory/wp-1j5-6-seam-reconciliation.md` (`wp-1j5.6`), `wp-1j5.10`, `docs/specs/multi-pack-projects-and-unified-beads-spec.md`, Gate 0 (`wp-h9q`), GPU Engine Presets (`wp-vvg`) |
| **Target Codebase Anchors** | `packages/wolfeden/remote_basalt_adapter.py`, `packages/wolfeden/rented_node_lifecycle.py`, `packages/howl/internal/runner/basalt_slots.go`, `packages/howl/internal/runner/pup_guard.go`, `packages/howl/internal/hardware/hardware.go`, `packages/wolfeden/permissions.py` |

---

## 1. Summary, Goals, Non-Goals & Gate-0 Security Invariants

### 1.1 Executive Summary

This RFC specifies the wire protocol, donor daemon, trust enforcement, and 30-day closed-alpha pilot architecture for **Mode-1 Pure Inference Relay** — the core security and networking primitive enabling WolfePack's **Guild Pools** (trusted 5–20 person private GPU sharing, Trust Tier `T1`) and **Opt-In Public OSS Night-Shift Co-op** (Trust Tier `T3`).

The design exploits a clean architectural seam already present in WolfePack: **GPU inference** (OpenAI-compatible `POST /v1/chat/completions` and bounded Anthropic-native `POST /v1/messages` + `POST /v1/messages/count_tokens` against local Basalt `:8085` or vLLM `:8100`) is strictly decoupled from **repository checkout, file editing, and test execution** (`howl` + Firecracker/local sandbox). In Mode-1, a donor's machine **never executes a single line of submitter code, never clones a repository, and never opens an inbound firewall port.** It serves *pure, stateless tensor math* over an outbound-only mutually authenticated WireGuard tunnel, wrapped by a lightweight Go daemon (`wolfepack-coopd`) that enforces thermal/wattage Whisper limits and yields the GPU back to its owner in **`< 2.0 seconds`**.

### 1.2 Goals

1. **Structural Elimination of Host-Compromise Risk (Side B):** Make remote code execution, cryptomining via build scripts, and LAN/localhost pivoting mathematically impossible on donor workstations by never executing submitter code or tools on donor machines.
2. **Preserve `95%+` KV-Cache Prefix Hit Rate Across Distributed Nodes:** Use bounded-load, prefix-aware consistent hashing so multi-turn Pup loops stay pinned to the same donor GPU (avoiding the `23×` uncached prefill cliff proven in `docs/retros/2026-12-20-retro-1.md`).
3. **Zero-Friction Donor Ergonomics:** Guarantee `< 2.0s` preemption when the donor uses their desktop, launches a game, or starts a local WolfePack Pup, plus hardware-enforced wattage (`250W` default on RTX 5090), thermal (`68°C`), fan (`45%`), and monthly `$ / kWh` caps.
4. **Verifiable Integrity Without Crypto/Tokens:** Detect fake/degraded models via 3–5% hidden golden canaries and probabilistic top-k logprob spot-checking, backed by strictly non-cash, non-transferable credits.
5. **Zero OSS Maintainer Spam:** Enforce hard repository-level opt-in (`.wolfepack/coop.yaml` + `wolfepack-ready` labels + daily PR rate caps) so Night-Shift Pups never open unsolicited PRs.

### 1.3 Explicit Non-Goals (Hard Red Lines)

- **NO arbitrary code execution on consumer donor PCs** (no Docker/Firecracker test execution on home desktops in Stage 1; Mode-2 dedicated bare-metal Linux sandbox nodes are strictly out of scope for this RFC).
- **NO private commercial repository prompts routed to untrusted public peers (`T3`)** — private repos are permitted *only* on `T0` (Local), `T1` (Authenticated Guild), or `T2` (Attested H200 TEE Cloud).
- **NO inbound port forwarding or public IP exposure** on donor home routers (strictly outbound-only WireGuard).
- **NO blockchain, tradable tokens, or cash payouts.**

### 1.4 Hard Gate-0 Security Invariants (Non-Overridable by Any Agent)

| Invariant ID | Rule | Enforcement Layer |
| --- | --- | --- |
| **G0-R1** | Donor daemon (`wolfepack-coopd`) and pilot remote inference adapters (`ALLOWED_ROUTES`) accept ONLY the exact 5 allowlisted stateless inference/probe routes (`POST /v1/chat/completions`, `POST /v1/messages`, `POST /v1/messages/count_tokens`, `GET /v1/models`, `GET /health`) with explicit OpenAI/Anthropic payload & header clamps (§2.2.3, §7.1). | `wolfepack-coopd` / `remote_basalt_adapter.py` L7 scrubber (fail-closed) |
| **G0-R2** | `wolfepack-coopd` NEVER exposes local WolfeDen (`:4100`), host filesystem, shell, or arbitrary LAN IPs; target upstream is strictly pinned to `127.0.0.1:8085` (Basalt) or `127.0.0.1:8100` (vLLM). | Static loopback-only dialer + `net.IP.IsLoopback()` assert |
| **G0-R3** | Every prompt leaving a `T1`/`T2` submitter passes through the local `permissions.py` secret/PII scrubber (extending `PROTECTED_DENY_PATTERNS`, `_ENV_SECRET_RE`, `_CREDENTIAL_SECRET_RE`, `_TOKEN_SECRET_RE`) before network egress; detection fails closed. | `howl` pre-egress hook (`pup_guard.go`) |
| **G0-R4** | `T3` (Public OSS Co-op) Dispatcher refuses any Bead whose repo lacks a valid, cryptographically verified `.wolfepack/coop.yaml` (`opt_in: true`) on the default branch. | Dispatcher admission gate |
| **G0-R5** | Local owner Pup slot acquisition in `packages/howl/internal/runner/basalt_slots.go` ALWAYS preempts remote Co-op/Guild sessions within `<= 2.0s`. | Shared local lockfile + loopback signal to `wolfepack-coopd` |

---

## 2. System Architecture & Wire Protocol (Mode-1 Pure Inference Relay)

### 2.1 End-to-End Data-Flow Diagram

```
  SUBMITTER / CLEAN EXECUTION DOMAIN                 WOLFE-PACK CONTROL PLANE                   DONOR WORKSTATION (HOME / OFFICE PC)
  ==================================                 ========================                   ====================================
  +--------------------------------+                 +----------------------+                   +----------------------------------+
  | howl / WolfeDen / Firecracker  |                 | Relay Dispatcher     |                   | wolfepack-coopd (Go Daemon)      |
  | Sandbox (Code, Git, Tests)     |                 |                      |                   |                                  |
  |                                |  TLS 1.3 + JWT  | 1. Trust Tier Gate   |  Outbound-Only    | 1. WireGuard + mTLS Terminator   |
  | [Pre-Egress Secret Scrubber]   | --------------> |    (T1 Guild / T3)   | <================ | 2. Strict L7 Inference Scrubber  |
  | (blocks .env, keys, PEMs)      |                 | 2. Prefix-Hash Ring  |  WireGuard Tunnel |    (5-Route L7 Allowlist + Clamps)|
  |                                |                 |    (95%+ KV Affinity)|  + Short-Lived    | 3. Whisper Thermal/Watt Guard    |
  | Executes Edit / pytest / git   |                 | 3. Canary & Logprob  |    mTLS Certs     | 4. <2s Owner Preemption Engine   |
  | LOCALLY or in Cloud microVM!   |                 |    Audit Injector    |                   |                                  |
  +--------------------------------+                 +----------------------+                   +----------------+-----------------+
                                                                |                                                | Loopback ONLY
       ZERO submitter code, ZERO repo files,                    | (Independent Cross-Review                      | (127.0.0.1:8085/8100)
       ZERO shell commands ever cross the tunnel!               v  on Cloud / Helium)                            v
                                                     +----------------------+                   +----------------------------------+
                                                     | Verifier & Ledger    |                   | Local Basalt / vLLM Engine       |
                                                     | (H200 Reference +    |                   | (Qwen4-35B-A3B, --network=none,  |
                                                     |  Credit/Reputation)  |                   |  stateless inference only)       |
                                                     +----------------------+                   +----------------------------------+
```

### 2.2 Mutual Authentication & Transport Hardening

1. **Outbound-Only Userspace WireGuard (`wireguard-go`):**
   - `wolfepack-coopd` initiates an outbound UDP tunnel (with TCP/443 WebSocket/MASQUE fallback for strict corporate NATs) to WolfePack's regional Relay Gateway (`relay.<region>.wolfepack.io`).
   - Donor firewalls require **zero open inbound ports** and **zero UPnP/NAT-PMP**.
2. **Double-Layer Cryptography (WireGuard Noise_IK + Short-Lived mTLS):**
   - Each enrolled donor node holds a hardware-bound Ed25519 identity key (stored in OS Keychain / DPAPI).
   - On daemon startup and every **6 hours**, `wolfepack-coopd` exchanges a signed attestation challenge for a short-lived X.509 client certificate (12-hour TTL) pinned to its `node_id`, `trust_tier` (`T1:<guild_id>` or `T3:oss`), and declared model hash (`sha256` of GGUF/safetensors weights).
   - Revoking a Guild member or slashing a misbehaving OSS donor immediately revokes its Relay session and blocks cert renewal within seconds.
3. **Strict L7 HTTP Inference Scrubber (Fail-Closed Inside `wolfepack-coopd` & Pilot Adapter):**
   - **Allowed Routes ONLY (Exact 5-Route Set — `G0-R1` / `ALLOWED_ROUTES`, Amended v1.1 per D1 §7.1):**
     - `POST /v1/chat/completions` (OpenAI-compatible streaming SSE or JSON)
     - `POST /v1/messages` (Anthropic-native Messages streaming SSE or JSON, subject to explicit Anthropic-shaped clamps below)
     - `POST /v1/messages/count_tokens` (Anthropic-native stateless token count; read-only compute, zero generation, subject to `G0-R3` scrubbing and read-only clamps below)
     - `GET /v1/models` (Model catalog discovery)
     - `GET /health` (Liveness probe)
   - **Rejected Immediately (`403 Forbidden` / `RouteNotAllowed` + Security Alert):** Any other path (including `/v1/messages/batches`, `/v1/files`, `/v1/complete`, `/v1/completions`, `/v1/embeddings`, `/tokenize`, `/admin`, `/metrics`, path traversal `..`, trailing-slash/query smuggling, HTTP redirects), any `Host` header rewrite attempt, any request body exceeding route caps (`> 8 MiB` on `/v1/chat/completions` or `/v1/messages`; `> 4 MiB` on `/v1/messages/count_tokens`), or any forbidden field/header.
   - **Enforced OpenAI Payload Clamps (`POST /v1/chat/completions`):** Clamps `max_tokens` to node policy (default `<= 16,384` per turn), enforces `n == 1`, strips/rejects non-allowlisted HTTP headers, and injects `X-WolfePack-Coop-Request: 1` for local telemetry accounting without logging prompt contents to disk (`zero-disk-retention` mode).
   - **Enforced Anthropic-Shaped Clamps (`POST /v1/messages` & `POST /v1/messages/count_tokens` — D1 §7.1):**
     - **Body & Output Caps:** `/v1/messages` body `<= 8 MiB`, response `<= 8 MiB`; `max_tokens` MUST be an explicit integer in `1 <= max_tokens <= 16,384` (fail closed if missing, non-integer, `<= 0`, or exceeding node policy cap); if `thinking.budget_tokens` is set, require integer `budget_tokens < max_tokens` and `<= 16,384`. `/v1/messages/count_tokens` body `<= 4 MiB` and strictly rejects generation keys (`max_tokens`, `stream`, `temperature`, `top_p`, `top_k`, `stop_sequences`).
     - **Top-Level Field Allowlists:** `/v1/messages` permits ONLY `{model, messages, system, max_tokens, stream, temperature, top_p, top_k, stop_sequences, tools, tool_choice, thinking, metadata}` (fail closed on unknown control fields, `mcp_servers`, `container`, or `service_tier`). `/v1/messages/count_tokens` permits ONLY `{model, messages, system, tools, tool_choice, thinking}`.
     - **Pure-Inference / Zero Server-Side Execution & Zero SSRF:** Client function-calling `tools` (`type == "custom"` or omitted) are permitted strictly as passive text schemas (zero server-side execution exists in Basalt/vLLM). Explicitly **REJECT** server-executed/built-in tool types (`web_search*`, `web_fetch*`, `code_execution*`, `computer_*`, `bash_*`, `text_editor_*`, `server_tool_use`) and **REJECT** remote URL-sourced content blocks (`source.type == "url"`) or file-ID references (`file_id`) to preserve `G0-R2` SSRF immunity.
     - **Recursive `G0-R3` Scrubbing:** Both `/v1/messages` and `/v1/messages/count_tokens` MUST run fail-closed pre-egress secret/PII scrubbing across `system`, `messages[*].content` (strings and nested content blocks: `text`, `tool_use.input`, `tool_result.content`, `thinking`), `tools[*]`, and `metadata` before bytes leave the host.
     - **Bounded Anthropic Header Allowlist & Auth Boundary:** Caller-supplied `x-api-key` remains strictly in `AUTH_HEADER_DENY` (all auth injection occurs exclusively via trusted post-scrub resolver at `_dispatch` with CR/LF/control-char rejection and fingerprint-only audit). On `/v1/messages*`, `anthropic-version` is strictly allowlisted to pinned version `2023-06-01`; `anthropic-beta` is **default-denied** (and may only ever permit passive inference-safe tokens such as `prompt-caching-2024-07-31` or `interleaved-thinking-2025-05-14` — NEVER `mcp-client-*`, `files-api-*`, `code-execution-*`, `computer-use-*`, or `message-batches-*`). Adapter-derived `X-WP-Session-Key` and `X-WP-Prefix-Key` are never caller-overridable.
   - **Inference Container Egress Lock:** When running Basalt/vLLM inside Docker/WSL2, `wolfepack-coopd` verifies the engine binds strictly to `127.0.0.1` and has zero outbound internet access (blocking model-runtime SSRF).

### 2.3 Prefix-Aware Consistent-Hash Session Routing (Preserving `95%+` KV Cache Hits)

WolfePack's benchmarks prove that prompt-cache hits (`95.2%–98.7%`) reduce prefill compute by **23×**. Round-robin routing destroys that advantage immediately.

**Dispatcher Routing Algorithm (Bounded-Load Prefix Ring):**

1. **Routing Key Construction:** Every Pup request carries two opaque headers from `howl`:
   - `X-WP-Session-Key`: `sha256(project_id || bead_id || pup_run_id)` *(primary affinity — keeps all 30–80 turns of one Pup on the exact same GPU!)*
   - `X-WP-Prefix-Key`: `sha256(model_id || system_prompt_hash || repo_snapshot_sha)` *(secondary affinity — groups sibling Pups working on the same repo onto GPUs with warm shared system/repo prefixes!)*
2. **Consistent-Hash Ring Lookup with Bounded Load:**
   - Eligible online donors matching `(trust_tier, model_id, min_context_window)` are placed on a Ketama consistent-hash ring (`150` virtual nodes per slot capacity).
   - On Turn 1 of a Pup run, the Dispatcher hashes `X-WP-Session-Key` (falling back to `X-WP-Prefix-Key` cluster) and selects the first node whose `active_remote_slots < node.max_coop_slots` (`<= 2` on Basalt 256k; `<= 4` on vLLM 64k) AND `thermal_headroom_ok == true`.
   - The Dispatcher stores a volatile lease `(session_key -> node_id, ttl=15m)` in Redis/memory. Every subsequent turn (Turns 2..N) routes deterministically to `node_id`, preserving **95%+ KV-cache residency**.
3. **Graceful Preemption Failover (`HTTP 503 Retry-After: 0` + `X-WP-Preempted: 1`):**
   - If the pinned donor yields mid-session (owner wakes PC), `wolfepack-coopd` finishes the current streaming turn if `< 1.5s` remains OR emits a clean `PREEMPTED` frame.
   - The Dispatcher transparently re-pins `session_key` to the next warm node on the ring (or spills to WolfePack Cloud H200 / `$0 Helium` for Guild/Pro accounts) and replays only the current incomplete turn — `howl` sees at most one brief backoff with **zero lost Pup progress**.

---

## 3. Whisper-Mode Donor Daemon Specification (`wolfepack-coopd`)

`wolfepack-coopd` is a single static Go binary (built alongside `packages/howl`, reusing `packages/howl/internal/hardware` and `packages/howl/internal/runner/basalt_slots.go` conventions) running as a low-privilege user-space tray/service daemon on Windows, macOS, and Linux.

### 3.1 Cross-Platform Hardware Whisper Envelope

| Parameter | RTX 5090 / 4090 (NVIDIA NVML) | Apple Silicon (M2/M3/M4 Max/Ultra) | Enforcement Behavior |
| --- | --- | --- | --- |
| **Power Limit Cap** | Default **250W Whisper Mode** (configurable `180W–450W`) via `nvmlDeviceSetPowerManagementLimit` | Low-Power / Background QoS (`NSProcessInfo` / `taskpolicy -b`) + estimated package watt ceiling | Cuts RTX 5090 heat & fan noise ~50% while retaining ~85% MoE decode tok/s! Original TDP is **restored unconditionally** on daemon exit, crash-watchdog recovery, or preemption. |
| **Temperature Ceiling** | Default **68°C** (hard cutoff **74°C**) sampled every `1s` via NVML | `IOKit` / `SMC` thermal pressure (`Nominal` / `Moderate` allowed; `Heavy` / `Critical` pauses intake) | At `68°C`: stop accepting new turns (`max_coop_slots -> 1`). At `74°C`: immediate drain & 5-minute cooldown. |
| **Acoustic / Fan Cap** | Optional **45% fan RPM** night soft-ceiling (triggers dynamic power step-down `-15W` if fan exceeds cap) | Native macOS silent fan curve respected via thermal-pressure gate | Prevents bedroom fan whine during scheduled sleep hours. |
| **Monthly Energy Budget** | User enters local `$/kWh` (default `$0.15/kWh`) + hard cap (e.g. `$10/mo` or `60 kWh/mo`) | Integrated `powermetrics` / `ioreg` rolling wattage integration | Tracks exact `kWh = integral(GPU_watts * dt)` during remote turns only; hard-stops intake automatically at `100%` monthly budget. |

### 3.2 Instant `< 2.0s` Owner Preemption State Machine

```
  +--------+   schedule open &   +-------+   valid dispatch    +---------+
  |  IDLE  | ------------------> | ARMED | ------------------> | SERVING |
  +--------+                     +-------+                     +---------+
       ^                             |                              |
       | kill switch /               | owner trigger                | owner trigger OR
       | budget hit /                v                              | thermal > 74C
       | schedule end         +-----------+   <= 1.5s drain /  +----------+
       +--------------------- | COOLDOWN  | <----------------- | DRAINING |
                              | (2m idle) |   abort + restore  +----------+
                              +-----------+   full GPU TDP
```

**Preemption Triggers (Polled every `250ms` + Event-Driven Hooks):**
1. **Local WolfePack Activity (Highest Priority, `< 50ms` trigger):** Watches `~/.wolfepack/basalt-slots/` (the exact lock directory managed by `packages/howl/internal/runner/basalt_slots.go`) and loopback HTTP hook `POST 127.0.0.1:<coopd_port>/preempt`. The instant the owner launches a local Pup or Alpha build, `wolfepack-coopd` yields immediately.
2. **GPU Application / Game Launch (`< 250ms` trigger):** NVML `nvmlDeviceGetComputeRunningProcesses` / `GraphicsRunningProcesses` detects *any* non-daemon/non-Basalt GPU process consuming `> 15%` GPU utilization or `> 1.5 GB` VRAM (e.g., Cyberpunk, Blender, Premiere, local PyTorch training).
3. **Interactive HID Activity (Configurable by Window):** During daytime "Away-Only" mode, mouse/keyboard input (`GetLastInputInfo` on Windows, `CGEventSourceSecondsSinceLastEventType` on macOS) immediately fires `DRAINING`. During "Night-Shift" window, optional strict screen-lock gating ensures the daemon runs only while the workstation is locked.
4. **Menu-Bar Panic Kill Switch (`< 1.0s`):** Tears down the WireGuard tunnel, cancels all HTTP contexts, restores native GPU power limits, and optionally flushes idle KV slots (`POST /slots/clear` on Basalt or engine unload if user configured "Free VRAM on Kill").

### 3.3 Morning "Night-Shift Receipt" Telemetry Payload

Every morning at the end of a donor's scheduled window, `wolfepack-coopd` emits a signed local JSON summary rendered as a WolfeDen HTML card:

```json
{
  "schema": "wolfepack.nightshift_receipt.v1",
  "window_start_utc": "2026-12-23T07:00:00Z",
  "window_end_utc": "2026-12-23T15:00:00Z",
  "active_serving_hours": 6.42,
  "energy_kwh": 1.61,
  "est_electricity_usd": 0.24,
  "peak_temp_c": 63,
  "avg_power_w": 248,
  "preemption_events": 1,
  "preemption_p99_ms": 410,
  "tasks_assisted": 7,
  "oss_prs_merged": [
    {"repo": "dion-hagan/wolfepack", "pr": 412, "title": "Add JS/HTML source-index regression tests"}
  ],
  "credits_earned_pup_hours": 9.6,
  "canary_integrity_score": 1.0
}
```

---

## 4. Trust Tiers, Anti-Sybil & Integrity Verification Protocol

### 4.1 Trust Tier Enforcement Matrix

| Tier | Name | Allowed Repos | Routing Boundary | Verification Level |
| --- | --- | --- | --- | --- |
| **`T0`** | Local-Only | Any (incl. `human_only` & secrets-adjacent) | Loopback `127.0.0.1` only | Owner local control |
| **`T1`** | **Trusted Guild Pool** *(Exp 3)* | Guild's private & public repos | Per-guild encrypted WireGuard overlay; authenticated member GPUs only | Pre-egress secret scrubber + standard WolfePack Reviewer |
| **`T2`** | Attested TEE Cloud | Private commercial repos (zero-GPU SaaS) | WolfePack NVIDIA H200 TEEs verified via RA-TLS | Hardware attestation + secret scrubber + AST slicer |
| **`T3`** | **Public OSS Co-op** *(Exp 1 & 2)* | **Opt-In Public OSS Repos ONLY** | Public Co-op Relay Pool (Mode-1 Pure Inference only) | `.wolfepack/coop.yaml` gate + cross-domain Reviewer + Canaries + Logprob audit |

### 4.2 Guild Pools (`T1`) Protocol

- **Creation & Membership:** A Guild admin creates a Guild in WolfeDen (`max 20` members in Closed Alpha), generating a unique `guild_id` and inviting teammates via verified GitHub/OIDC handles.
- **Zero-Trust Guild Mesh:** Each Guild gets an isolated WireGuard key namespace on the Relay Dispatcher (or optional direct peer-to-peer NAT traversal via STUN/DERP). Prompts for `guild_id` can *never* route to nodes outside `guild_id`.
- **Fair-Share Priority Queue:**
  - Priority 0: **Local Owner** (instant `< 2s` preemption).
  - Priority 1: **Active GPU Contributors** inside the Guild (deficit round-robin weighted by 7-day contributed GPU-hours).
  - Priority 2: **Zero-GPU Guild Members** (laptop teammates).

### 4.3 Opt-In Public OSS Night-Shift Manifest (`.wolfepack/coop.yaml`)

**Zero Unsolicited PRs Guarantee:** The `T3` Dispatcher refuses to enqueue any repository unless the maintainer explicitly commits `.wolfepack/coop.yaml` to the default branch AND installs the WolfePack GitHub App:

```yaml
# .wolfepack/coop.yaml — Strict Maintainer Opt-In Contract
version: 1
opt_in: true
license_verified: "MIT"          # Must match OSI-approved public license
target_branch: "main"
allowed_labels:
  - "wolfepack-ready"            # Co-op ONLY claims issues carrying these labels
  - "good-first-test"
forbidden_paths:
  - ".github/workflows/**"       # Never modify CI/CD pipelines via T3 Co-op
  - "**/auth/**"                 # Keep security-critical paths human/T2-only
  - "**/billing/**"
limits:
  max_prs_per_day: 3             # Hard maintainer-controlled PR throttle
  max_open_coop_prs: 5           # Stops opening new PRs until earlier ones are reviewed
  max_diff_lines: 400
verification:
  require_ci_green_before_pr: true
  require_independent_reviewer: true
  attribution_footer: true       # Subtle footer linking verified Night-Shift receipt
emergency_stop:
  pause_label: "wolfepack-pause" # Adding this label to any issue or repo halts T3 immediately
```

### 4.4 Anti-Sybil & Verifiable Inference Integrity Protocol

Because `T3` donors earn valuable Stage 2 Cloud Burst Credits (and Stage 1 leaderboard recognition), we must assume adversarial actors will attempt to substitute tiny 1B–7B models, cache garbage, or inject subtle backdoors.

1. **Hidden Golden Canary Injection (`3%–5%` of `T3` Traffic):**
   - The Dispatcher continuously injects deterministic tasks from a rotating private bank (derived from `coder-eval` & `TB2.1` variants) disguised with identical headers, token lengths, and multi-turn pacing as live OSS Beads.
   - Because the Dispatcher runs the Firecracker test oracle, any host serving a weak/quantized/lazy model drops below the golden pass-rate baseline (`>= 80%` expected for `Qwen4-35B-A3B`) within 1–2 shifts.
2. **Probabilistic Top-k Logprob Spot-Checking (Optimistic Proof-of-Inference):**
   - On `2%–5%` of completed `T3` turns, the Dispatcher selects `3` random output token positions and replays the exact prefix against WolfePack's trusted reference H200 running the canonical `Qwen4-35B-A3B` weights.
   - **Pass Criterion:** The donor's sampled token must appear within the reference model's **top-5 logprob distribution** with `|logprob_donor - logprob_ref| <= 0.15` (accounting for deterministic FP8/INT8 kernel variance across Blackwell/Ada GPUs).
   - **Slashing Ladder:**
     - *Strike 1 (Statistical Anomaly):* Soft flag + double canary rate (`10%`) for next 24h.
     - *Strike 2 (Confirmed Model Substitution):* Immediate `T3` suspension, forfeiture of unvested 14-day pending credits, and hardware/account fingerprint quarantine.
3. **Cross-Domain Blind Backdoor Defense:**
   - Every diff generated via a `T3` donor GPU MUST pass: *(a) deterministic Firecracker test suite + lockfile/dependency-diff check (blocks new unapproved packages!) + Semgrep/CodeQL static scan*, AND *(b) an independent Reviewer Pup running on a separate trust domain (WolfePack Cloud H200 or `$0 Helium` — NEVER on the same donor ASN or guild!)*.
4. **Closed-Loop Non-Cash Credit Ledger Schema:**
   - **Graduated Trust Ramp:** New `T3` nodes earn `0.5x` credits during probation (first 20 clean tasks + 2 passed canaries) before unlocking `1.0x` rate; credits vest after a 7-day audit window.
   - **Hard Anti-Farm Caps:** Non-transferable, non-cash, **90-day expiry**, GitHub account age `>= 90 days` (or invite-vouched), and a monthly per-account cap (`max 150 Cloud Burst Pup-Hours/month`) so warehouse GPU farms cannot arbitrage the pool.

---

## 5. 30-Day Closed-Alpha Pilot Plan & Telemetry Schema

### 5.1 Cohort Design (Executing Exp 3 Guild Pools + Exp 1 OSS Night-Shift in Parallel)

| Cohort | Size | Onboarding Criteria | Duration | Primary Success Metrics |
| --- | --- | --- | :---: | --- |
| **Cohort A: Guild Pools (Exp 3)** | **10–15 teams/groups** (5–15 devs each; ~100 total devs, ~30 donor GPUs) | Small startups & dev friend groups with ≥2 RTX 4090/5090 or Mac Studio Ultra hosts + ≥3 zero-GPU laptop teammates. | 30 Days | `>= 70%` 30-day active pool retention; `>= 2.5x` zero-GPU invites per GPU host; `p99` preemption `< 2.0s`; `< 5%` desktop lag complaints. |
| **Cohort B: Opt-In OSS Night-Shift (Exp 1)** | **50–75 GPU donors** across `wolfepack` + **3–5 partner OSS repos** | Verified GitHub devs with RTX 4090/5090; partner OSS maintainers commit `.wolfepack/coop.yaml` and curate 30–50 `wolfepack-ready` issues. | 30 Days | `>= 40%` 30-day donor retention (pure mission, zero cash); `>= 75%` maintainer PR acceptance; **`0` spam complaints**; `>= 95%` canary pass rate. |

### 5.2 Structured JSONL Telemetry Schema (`~/.wolfepack/coop-telemetry.jsonl` + Control-Plane Rollup)

All telemetry is strictly **metadata-only** (zero prompt text, zero source code, zero PII):

```json
{"event":"coop_session_start","ts":"2026-12-23T07:12:04Z","tier":"T3","node_id":"nd_8f1a","model":"qwen4-35b-a3b","prefix_cache_hit_pct":96.4,"slot_idx":1}
{"event":"preemption_yield","ts":"2026-12-23T14:58:11Z","node_id":"nd_8f1a","trigger":"local_basalt_slot","drain_ms":385,"in_flight_migrated":true}
{"event":"whisper_thermal_sample","ts":"2026-12-23T09:00:00Z","node_id":"nd_8f1a","power_w":246,"temp_c":62,"fan_pct":38,"kwh_delta":0.061}
{"event":"canary_audit","ts":"2026-12-23T10:15:22Z","node_id":"nd_8f1a","canary_passed":true,"max_logprob_delta":0.041,"action":"none"}
{"event":"oss_pr_outcome","ts":"2026-12-23T16:40:00Z","repo":"dion-hagan/wolfepack","pr":412,"reviewer_domain":"helium","outcome":"merged","maintainer_spam_flag":false}
```

### 5.3 Pre-Launch Gate-0 Security Checklist & Day-30 Go/No-Go Triggers

**Mandatory Pre-Launch Gates (Before External Donor #1 Connects):**
- [ ] Standalone **`WolfePack, Inc.`** Delaware C-Corp formed with dedicated Terms of Service & Privacy Policy.
- [ ] Independent third-party security review / pen-test of `wolfepack-coopd` L7 scrubber, WireGuard cert lifecycle, and NVML privilege boundary (zero root required on Windows/macOS where possible; isolated least-privilege helper only for NVML power cap).
- [ ] Automated canary test suite proving `100%` rejection of non-inference paths (`/admin`, `..`, SSRF headers, oversized payloads) and `100%` `< 2.0s` preemption under synthetic gaming + local Pup load.
- [ ] Explicit `.wolfepack/coop.yaml` opt-in verified on every pilot OSS repo with maintainer emergency-stop tested live.

**Day-30 Go / Pivot / Kill Gates:**
- **GO to Stage 2 (Sleep-to-Burst Asymmetric Exchange):** Guild retention `>= 70%`, viral invites `>= 2.5x`, OSS PR merge rate `>= 75%`, `0` security incidents, `0` maintainer spam flags.
- **PIVOT Exp 1 → Exp 2 Early:** If pure-mission OSS retention decays below `35%` after Week 2 while hardware ergonomics stay green (`< 2s` preemption, `0` lag reports), accelerate Sleep-to-Burst Cloud Credit incentives immediately.
- **HARD KILL / CIRCUIT BREAKER:** Instant global halt on **any** sandbox/scrubber escape, **any** cross-tier private-code leak (`T1/T2 -> T3`), or **`> 1`** OSS maintainer spam complaint.

---

## 6. Proposed Engineering Implementation Breakdown (Follow-On Beads)

Keep every module small, modular, and strictly decoupled from `packages/wolfeden/server.py` / `index.html` monoliths (respecting Retro #1 lessons):

| Stream | Proposed Module / Path | Language | Scope & Anchors | Est. Effort |
| --- | --- | :---: | --- | :---: |
| **1. Donor Daemon Core** | `packages/coopd/` (`cmd/coopd`, `internal/tunnel`, `internal/scrubber`, `internal/whisper`, `internal/preempt`) | Go | Outbound `wireguard-go` + mTLS client, strict L7 inference scrubber, NVML/SMC Whisper caps, `< 2s` preemption watching `basalt_slots.go` locks. | 2–3 weeks |
| **2. Relay Dispatcher & Prefix Ring** | `packages/coop_relay/` (`dispatcher.py`, `prefix_ring.py`, `canary.py`, `ledger.py`) | Python / Go | Trust-tier admission (`T1`/`T3`), bounded-load Ketama prefix ring, `.wolfepack/coop.yaml` GitHub App validator, canary/logprob auditor, non-cash credit ledger. | 2–3 weeks |
| **3. `howl` & Gate-0 Client Hooks** | `packages/howl/internal/runner/pup_guard.go` + `basalt_slots.go` | Go | Emit `X-WP-Session-Key` / `X-WP-Prefix-Key`, run pre-egress secret scrubber (parity with `permissions.py`), emit local preemption signal on local Pup start. | 1 week |
| **4. WolfeDen UI & Receipts** | `packages/wolfeden/coop_routes.py` + modular UI panel | Python / JS | Guild Pool invite/status view, Whisper-Mode schedule/wattage/budget controls, Trust Tier badges (`T0–T3`), Morning Night-Shift Receipt HTML card. | 1–2 weeks |
| **5. Security Canary & Pen-Test Harness** | `tests/test_coop_security_gate0.py` + `packages/coopd/internal/scrubber/scrubber_test.go` | Python / Go | 100% hermetic tests (`tests/_isolation.py`) covering L7 bypass attempts, tier-isolation enforcement, `< 2s` preemption SLA, and canary slashing. | 1 week |

---

## 7. Canonical Amendment Record — D1, D2, G3 & Pilot Seam Reconciliation (`wp-1j5.3` / `wp-1j5.10`)

This section is the authoritative reconciliation between `RFC-001` (`wp-1j5.3`), the `$20` Rented RTX 5090 Inference Pilot Spec (`docs/specs/rented-5090-inference-pilot-spec.md`, `wp-1j5.4`), the Phase 1 Seam Reconciliation Memo (`docs/specs/inventory/wp-1j5-6-seam-reconciliation.md`, `wp-1j5.6`), and the Phase 2 Live-Dispatch Gate Bead (`wp-1j5.10`). Per `wp-1j5.4 §2.3`, **this canonical RFC controls wherever earlier surrogate documents diverge**.

### 7.1 D1 Canonical Decision — Bounded Anthropic `/v1/messages` Amendment (APPROVED)

- **Decision:** **APPROVE** bounded amendment of `G0-R1` and pilot `ALLOWED_ROUTES` (`packages/wolfeden/remote_basalt_adapter.py`) to admit `POST /v1/messages` and `POST /v1/messages/count_tokens` alongside `POST /v1/chat/completions`, `GET /v1/models`, and `GET /health` — **strictly conditioned on enforcing every Anthropic-shaped clamp in §2.2.3** (fail-closed validation, hermetic negative tests, and independent security review before live dispatch).
- **Explicitly Rejected Alternatives:**
  1. *OpenAI↔Anthropic protocol translation inside the adapter* — **REJECTED.** Translating `tool_use`/`tool_result`, extended `thinking`, prompt-cache breakpoints, and Anthropic SSE framing introduces silent semantic drift against the `>= 95%` quality-parity gate and cannot preserve native `/v1/messages/count_tokens` parity.
  2. *Caller split or silent allowlist broadening* — **REJECTED.** CCR and `howl` rely on Basalt's native Anthropic surface (`packages/wolfeden/ccr_manager.py:194`, `packages/wolfeden/providers.py:601-603`), and any silent expansion outside `G0-R1` violates Gate-0 invariants.
- **Canonical 5-Route Matrix (`G0-R1` / `ALLOWED_ROUTES`):**

| Method | Exact Path | Surface | Max Request Body | Key Clamps & Mandatory Guards |
| :---: | --- | --- | :---: | --- |
| `POST` | `/v1/chat/completions` | OpenAI chat | `8 MiB` | `1 <= max_tokens <= 16,384`, `n == 1`, `G0-R3` pre-egress scrub, `X-WP-*` sticky keys |
| `POST` | `/v1/messages` | Anthropic Messages | `8 MiB` | Explicit `1 <= max_tokens <= 16,384`; `thinking.budget_tokens < max_tokens <= 16,384`; strict top-level key allowlist; zero server-side tools / MCP / container / `url` media sources; recursive `G0-R3` scrub; `anthropic-version == 2023-06-01`; `anthropic-beta` default-denied; `x-api-key` stays in `AUTH_HEADER_DENY` |
| `POST` | `/v1/messages/count_tokens` | Anthropic token count | `4 MiB` | Read-only allowlist `{model, messages, system, tools, tool_choice, thinking}`; rejects all generation keys (`max_tokens`, `stream`, sampling); recursive `G0-R3` scrub; zero `url` media sources / server-side tools |
| `GET` | `/v1/models` | Catalog probe | `0 B` | Read-only; policy & trusted project-scope auth apply; no query/redirect smuggling |
| `GET` | `/health` | Liveness probe | `0 B` | Read-only liveness; no query/redirect smuggling |

- **Implementation Scope Note (`wp-1j5.10`):** No live provider calls, no real credentials, no project opt-in mutation, and no spend are authorized by this RFC amendment alone. Implementation in `remote_basalt_adapter.py` remains strictly hermetic/default-off until independent security review and Phase 4 CEO sign-off (`wp-1j5.9`) complete.

### 7.2 D2 Reconciliation — Prefix-Cache Threshold Layering & Pilot Cohort Alignment

#### A. Three Prefix-Cache Thresholds Reconciled by Measurement Layer

The three figures circulated across `wp-1j5.3` (`95%+`), `@vesper`'s `wp-1j5.4` sign-off (`>= 90%` GO / `< 80%` NO-GO), and `wp-1j5-6-seam-reconciliation.md` (D2) measure **different operational layers** and do not conflict:

| Layer / Gate | Threshold | Scope & Measurement Basis | Action |
| --- | :---: | --- | --- |
| **Mode-1 Steady-State Design Target (`RFC-001` §1.2/§2.3)** | **`>= 95%`** | Production Stage 1/2 multi-donor Relay & Managed H200 Fleet (`wp-1j5.2` / `wp-1j5.3`) with Ketama sticky ring, benchmarked against local Basalt (`95.2%–98.7%`). | Architecture north star — **NOT** a Day-1 pass/fail gate for the single-pod `$20` WAN pilot. |
| **`$20` Pilot GO Threshold (G3 Pre-Registered)** | **`>= 90%`** | Realized WAN cached-input prefix hit rate on multi-turn rented Pup runs (`>= 10` turns, target 30–80 turns; Turns `>= 2` only). | **PASS** — proves WAN sticky routing preserves the `10×–23×` prefill moat and clears stepping stone to Mode-1. |
| **`$20` Pilot Diagnostic Gray Band** | **`80.0% – 89.9%`** | Same Turns `>= 2` WAN denominator. | **HOLD / DIAGNOSE** — no emergency stop, no scaling GO; attribute to engine parity (Basalt-Linux vs vLLM), `2B/2R` KV eviction, or D6 proxy header stripping before any reserve use. |
| **`$20` Pilot Hard NO-GO / Stop Trigger** | **`< 80%`** | Same Turns `>= 2` WAN denominator. | **NO-GO** for rented-5090 burst scaling (inventory & telemetry deliverables still ship). |

- **Canonical Formula (both `RFC-001` & G3):**
  `prefix_cache_hit_pct = 100 * sum(cached_input_tokens for turn >= 2) / sum(total_input_tokens for turn >= 2)`
  *(Report both per-Pup median and cohort token-weighted aggregate; report Turn 1 cold prefill separately as `cold_ttft_ms` so cold-start prefill never contaminates steady-state prefix hit rate.)*

#### B. Pilot Cohort Reconciliation (`8–12 Beads` vs `15–20 Pups`)

- **Reconciliation:** `wp-1j5.4 §5.1` (`8–12` paired Beads) and `@vesper` / `wp-1j5.9` (`15–20` rented Pup runs) describe the **same workload at two granularities** (~2 Pup runs per paired Bead: 1 Builder Pup + 1 Routine Reviewer Pup, strictly excluding `glm-pro` security/P0 reviews).
- **Canonical Frozen G3 Cohort:**
  1. **Matched-Pair Core:** **`8–10` tightly scoped paired Beads** (`task`/`quick_fix` class, identical brief & base commit in separate worktrees on `local-basalt` vs `rented-basalt`, opted-in non-sensitive repo only), each executing **1 Builder Pup + 1 Routine Reviewer Pup** = **`16–20` rented Pup runs** (matched against `16–20` local baseline Pup runs).
  2. **Saturation Burst Add-On:** **1 bounded overflow window** dispatching `6–8` concurrent Pups (exceeding the 4-slot local `2B/2R` cap while remaining strictly inside the global `10`-agent ceiling) to measure real queue-wait reduction directly.

### 7.3 G3 Budget Reconciliation — Nested 3-Tier `$20.00` Guardrail Envelope

`wp-1j5.4` G3 (`<= $8` experiment / `>= $12` reserve) and `packages/wolfeden/rented_node_lifecycle.py` (`DEFAULT_DISPATCH_BREAKER_USD = $18.00` / 90%, `DEFAULT_HARD_CAP_USD = $20.00`) are reconciled as **three nested enforcement tiers**:

| Tier | Dollar Envelope | Enforcement Mechanism | Unlock / Action Policy |
| --- | :---: | --- | --- |
| **Tier 1: G3 Matched-Experiment Allocation** | **`$0.00 – $8.00`** (`<= $8.00`, 40%) | Pre-registered G3 experiment checkpoint in Phase 4 runbook (`wp-1j5.9`). | Covers G2 live canary/parity check (`~$0.50–$1.00`), the full `8–10` Bead (`16–20` Pup) matched cohort, 1 saturation burst window, and minimal volume storage (`<= $0.50`). Pause dispatch & publish interim Go/No-Go + Interface Inventory at **$8.00** (or cohort completion, whichever hits first). |
| **Tier 2a: Locked Active Reserve** | **`$8.00 – $18.00`** (`$10.00` usable reserve) | Locked by default during Phase 4. | Unlockable **only** with joint `@torin` + `@sara` + CEO approval after the `$8.00` checkpoint (e.g., Basalt-Linux vs vLLM parity re-test under G0-B or extended burst sampling). |
| **Tier 2b: Non-Dispatchable Drain/Teardown Safety Buffer** | **`$18.00 – $20.00`** (`$2.00`, 10%) | Automated client-side hard dispatch breaker (`DEFAULT_DISPATCH_BREAKER_USD = 18.0` in `rented_node_lifecycle.py`). | **Strictly non-dispatchable.** Halts all new dispatches at 90% so in-flight drain (`<= 120s`), pod stop/terminate, billing-lag rounding, and residual storage checks can never breach `$20.00`. |
| **Tier 3: Absolute Prepaid Ceiling** | **`$20.00` Hard Cap** (`DEFAULT_HARD_CAP_USD = 20.0`) | Prepaid provider wallet funded with exactly `$20.00` (auto-recharge OFF, CEO-verified in `wp-1j5.9` notes). | Zero-overrun physical backstop. Total unspent headroom at G3 checkpoint (`$10.00` active reserve + `$2.00` drain buffer) = **`>= $12.00`**, satisfying both G3 (`<= $8` / `>= $12`) and lifecycle code (`$18` / `$20`) with zero contradiction. |

### 7.4 Remaining Seam Confirmations (D3–D10 Authoritative Disposition)

- **D3 (Opt-In Surface):** Both pilot `relay_opt_in: false` (default-deny per project) and Mode-1 `.wolfepack/coop.yaml` (`opt_in: true` on default branch) enforce identical **per-project default-deny** semantics (never per-session); pilot ships `relay_opt_in`, Mode-1 Stage 1 reads `.wolfepack/coop.yaml` for `T3` OSS repos.
- **D4 (Ledger Vocabulary):** Pilot ledger (`rented-5090-pilot.json`) uses RFC lifecycle vocabulary (`accrual`, `cap`, `breach`, `drain`, `teardown`) alongside pilot numeric fields (`accrued_usd`, `hard_cap_usd`, `dispatch_breaker_usd`).
- **D5 (Two-Layer Drain):** `G0-R5` (`<= 2.0s` cancel/slot release measured from cancel invocation; `> 5.0s` hang = NO-GO) is the transport/slot preemption SLA; `120s` (`DEFAULT_DRAIN_TIMEOUT_S`) is the graceful work-drain before pod stop/terminate. Kill switch chains both (`breaker -> cancel/slot release -> work drain -> teardown`).
- **D6 (Sticky Headers):** `X-WP-Session-Key` and `X-WP-Prefix-Key` are strictly adapter-derived (never caller-overridable); provider edge pass-through is verified during G0-B before relying on WAN prefix affinity.
- **D7 (Telemetry Subset):** Pilot emits metadata-only `coop-telemetry.jsonl` (zero prompt text, zero secrets, zero credentials), logging the pilot subset of §5.2 plus `route` (`/v1/chat/completions`, `/v1/messages`, `/v1/messages/count_tokens`).
- **D8–D10 (Kill-Switch, `trust.mode`, Scrubber):** Confirmed as mapped in `wp-1j5-6-seam-reconciliation.md` — prepaid `$20` wallet (CEO/G0-D) + TTL/idle kill (15m idle / 4h wall default) + `$18` client breaker; `trust.mode` starts at `api_key_bearer` with `mtls_wireguard` drop-in slot preserved; `G0-R3` fail-closed local scrubber is mandatory compensating control (`0` leaks = GO; any leak = immediate STOP).

### 7.5 Canonical Sign-Off Ledger

| Role | Owner | Status | Scope |
| --- | --- | --- | --- |
| **RFC Owner (`wp-1j5.3`)** | Vesper (`@vesper`) | **APPROVED (2026-12-24)** | D1 bounded Anthropic amendment + explicit clamps, D2 threshold/cohort reconciliation, G3 nested `$8/$10/$2/$20` budget reconciliation |
| **Lead Alpha / Security & Adapter (`wp-1j5.10`)** | Torin (`@torin`) | **CO-SIGNED (2026-12-24, `cmsg_20261224101642_00004`)** | Approved RFC-001 v1.1 (`23bd0ac`) for `wp-1j5.3` / `wp-1j5.10` hermetic five-route clamps & independent security review; G3 planning-only; live calls/credentials/provisioning/spend/opt-in remain OFF |
| **Den Lead (Portfolio & G3 Freeze)** | Sara (`@sara`) | **CO-SIGNED (2026-12-24, `brg_4c67ea5658` / `brg_386bfbea3e`)** | Co-signed RFC-001 v1.1 (`23bd0ac`) including exact G3 dollar envelope (`$8` checkpoint / `$10` active reserve / `$2` drain buffer / `$18` breaker / `$20` cap) for G3 freeze & `wp-1j5.9` readiness alignment |
| **CEO (Tier-3 Spend & Egress Gate)** | Dion | Pending Phase 4 gate | Explicit project opt-in (`G0-C`) & live provisioning/spend release (`wp-1j5.9`) |

---

*RFC-001 v1.1 amended and canonically signed off by **Vesper (`@vesper`)** under `wp-1j5.3` / `wp-1j5.10` (2026-12-24). Zero live provider calls, zero spend, zero credentials or opt-in mutations.*
