# G0-A/B RunPod Verification & `wp-9jw` API Key Scope Matrix

- **Date:** `2026-12-29` (UTC)
- **Author:** Cedar (Builder Pup on `$0 helium`)
- **Related Beads:** `wp-1j5`, `wp-1j5.4`, `wp-1j5.6`, `wp-1j5.9` (Phase 4 spend gate), `wp-9jw` (API key scope matrix)
- **Inventory Artifact:** [runpod-rtx5090.yaml](file:///C:/code/wolfepack-wt/torin-wp-1j5-g0ab-runpod-verify/docs/specs/inventory/runpod-rtx5090.yaml)
- **Parent Pilot Spec:** [rented-5090-inference-pilot-spec.md](file:///C:/code/wolfepack-wt/torin-wp-1j5-g0ab-runpod-verify/docs/specs/rented-5090-inference-pilot-spec.md)
- **Spend & Safety Posture:** **`$0.00` spent · `0` pods created · `0` live RunPod API calls · `0` secrets/keys/emails/private IPs.** Every live-pod telemetry field remains honestly pending G2 (`observed = 0`).

---

## 1. G0-A: Verified RunPod RTX 5090 Rate Card (`documented`, 2026-12-29)

All figures below come from official public RunPod documentation verified at `$0` on `2026-12-29`. Live region stock and per-host quotes remain pending `G0-A-1` / `G2`.

| Item | Tier / Condition | Documented Rate | Billing Granularity | Notes |
| --- | --- | --- | --- | --- |
| **RTX 5090 32GB (Community Cloud)** | Vetted independent hosts | **`~$0.69/GPU-hr`** | Per second (on-demand) | Matches `rented_node_lifecycle.DEFAULT_HOURLY_RATE_USD = 0.69` |
| **RTX 5090 32GB (Secure Cloud)** | Partner data centers | **`~$1.39/GPU-hr`** | Per second (on-demand) | `~2.01×` Community Cloud |
| **Network Volumes (persistent NFS)** | Attached/running or stopped | **`$0.07–$0.09/GB-month`** | Hourly | Volume discount down to `$0.05/GB-month` above 1 TB |
| **Pod Container & Volume Disks** | While pod is **running** | **`$0.10/GB-month`** | Continuous | Released on `terminate` |
| **Pod Container & Volume Disks** | While pod is **stopped** | **`$0.20/GB-month`** | Continuous | **2× running rate** — key input for Q2 stop-vs-terminate policy |
| **Data Ingress & Egress** | Standard Pod connections | **`$0.00/GB`** | None | No per-GB penalty for pulling `.basalt`/HF weights or returning completions |

### Stop-vs-Terminate Policy Impact (Pilot Spec §3.6 & Q2)
- **`stop`** halts GPU billing immediately on per-second pods, **keeps** the pod disk persistent, and **doubles** pod disk billing to **`$0.20/GB-month`**.
- **`terminate`** releases both GPU billing and pod container/volume disk billing.
- **Persistent Network Volumes** continue billing at **`$0.07–$0.09/GB-month`** whether attached, stopped, or unattached until explicitly deleted.
- **Implication:** For burst pauses longer than the warm-volume reuse window, prefer **terminate** (or keep only the minimal Network Volume deleted at teardown) so zero residual storage lingers after pilot closeout.

---

## 2. `$20` Hard-Cap Pilot Budget Math (Strictly Locked Until `wp-9jw` + Phase 4 `wp-1j5.9`)

The pilot enforces a **`$20.00` hard cap** with a **`$18.00` (90%) client-side dispatch breaker** (pilot spec §3.6, `@vesper` layer 3).

| Cloud Tier | Hourly Rate | Hours at `$18.00` Breaker (90% of `$20`) | Bounded 2–4 hr Pilot Cost | Reserve Headroom |
| --- | --- | --- | --- | --- |
| **Community Cloud** | `$0.69/GPU-hr` | **`~26.0` GPU-hrs** (`~25.5` hrs after 50 GB volume/disk cushion) | `$1.38–$2.76` compute + `<$0.10` storage | `~$17.14–$18.52` |
| **Secure Cloud** | `$1.39/GPU-hr` | **`~12.9` GPU-hrs** | `$2.78–$5.56` compute + `<$0.10` storage | **`$12+` headroom** |

> **Spend lock:** No GPU rental spend is authorized by this verification pass. Prepaid wallet funding (`$20`, auto-recharge OFF), key creation (`wp-9jw`), and Phase 4 (`wp-1j5.9`) sign-off are strictly CEO-gated.

---

## 3. G0-B: Linux Inference Engine Parity Ladder (RTX 5090 Blackwell `sm_120`)

Local Basalt runs on Windows x64 (`scripts/start-basalt.ps1:67`); cloud pods run Linux x86-64. Public release documentation confirms a 3-tier parity ladder:

| Tier | Engine | Requirements | Model / Quant / KV / API Surface | Status / G2 Risk |
| --- | --- | --- | --- | --- |
| **Tier 1 (Primary — Full Parity)** | **Native Basalt Linux** (`jesdga95/basalt`) | Linux x86-64 (`glibc 2.38+`, GCC 13+ if building), NVIDIA Driver **R580+**, **CUDA 13** (`cuBLAS` runtime); prebuilt x86-64 GitHub Releases + CMake/Ninja build | Unified `.basalt` packs (NVFP4 + MXFP4/MXFP8 + hot/cold MoE expert tiering); **native OpenAI (`/v1/chat/completions`, `/v1/models`) AND native Anthropic (`/v1/messages`, `/v1/messages/count_tokens`)**; `bin/basalt doctor` & `bin/basalt serve --config basalt_config.json` | **Key G2 boot check:** host must expose NVIDIA Driver R580+ / CUDA 13; if CUDA 12.8 only, drop automatically to Tier 2 |
| **Tier 2 (Fallback — Proven Linux Blackwell)** | **vLLM Linux** (`v0.12/v0.13+`) | CUDA 12.8+, native `sm_120` CUTLASS + FlashInfer kernels | `--quantization modelopt_fp4` (NVFP4), `--kv-cache-dtype fp8_e4m3`, `--enable-chunked-prefill`, OpenAI `/v1/chat/completions` | Expected deltas vs local Basalt (no `dflash2` / `ple-io` parity) must be measured in §5.2 canary suite |
| **Tier 3 (Secondary Fallback)** | **SGLang Linux** (`sm_120`) | Blackwell container image with `sgl-kernel` explicitly compiled for `sm_120` | Keep behind Tier 1 & Tier 2 | Secondary fallback only if Tier 1 & Tier 2 fail G2 parity |

---

## 4. `wp-9jw`: Official RunPod API Key Scope Matrix & Two-Key Human-Held Split

Source: `docs.runpod.io/get-started/credentials` (verified `2026-12-29`, `$0` public docs pass).

### 4.1 Console Master Tiers (`Settings -> API Keys`)

| Tier | Gateway Behavior | Suitable Pilot Use |
| --- | --- | --- |
| **`All`** | Full account read/write across all APIs | **Do NOT use** for the pilot (violates least privilege) |
| **`Read Only`** | Blocks ALL mutations at gateway | Safe for `runpodctl pod list`, `runpodctl gpu list`, `runpodctl billing`, inventory & cost polling (`$0` spend capability) |
| **`Restricted`** | Granular per-API (`None` / `Restricted` / `Read/Write` / `Read Only`) and per-Serverless endpoint scoping | Human-held pod lifecycle key ONLY (Pods `Read/Write`) |

CLI authentication uses `runpodctl doctor` (writes `~/.runpod/config.toml`) or `RUNPOD_API_KEY` env var (takes precedence). Never store literal keys in repo, Beads, PRs, logs, or transcripts.

### 4.2 Critical Finding (`wp-9jw`)
Public RunPod documentation does **NOT** enumerate separate permission flags splitting `pod:create` from `pod:stop`/`pod:terminate` — Pod mutations share **`Read/Write`** scope.

Therefore the fail-closed, least-privilege `wp-9jw` design is a **Two-Key Human-Held Split**:
- **Key 1 (`Read Only`):** inventory reads, `gpuTypes`/billing queries, and budget-ledger polling (`0` spend capability).
- **Key 2 (`Restricted` — Pods `Read/Write`):** held **exclusively by Dion**; **NEVER** created, pasted, or supplied until G2 / Phase 4 (`wp-1j5.9`) CEO sign-off. Used only for the single G2 create-and-stop dry run and Phase 4 teardown / kill-switch.

### 4.3 Step-to-Permission Mapping (1-to-1 with Pilot Spec §2.5 & §3.6)

| Pilot Step (Spec Ref) | Action | Required Key Tier | Holder | Spend Risk |
| --- | --- | --- | --- | --- |
| **G0-A Rate / Stock Polling** (§2.5, §7.4) | `gpuTypes` / `pod list` / `billing` read | **Key 1 (`Read Only`)** | Human / approved read-only probe | `$0.00` (mutations blocked at gateway) |
| **G0-B Engine Parity Docs** (§2.5, §3.5) | Public docs review (`jesdga95/basalt`, vLLM, SGLang) | None | Pup / Alpha | `$0.00` |
| **G1 Adapter & Guardrails CI** (§2.5) | Mocked provider tests, `probe --validate`, unit tests | None | Pup / CI | `$0.00` |
| **G2 Boot & Create/Stop Dry-Run** (§2.5) | Single RTX 5090 (or CPU) create -> `nvidia-smi` -> stop/terminate timing check | **Key 2 (`Restricted` Pods `Read/Write`)** | **Dion only** | Bounded (`<= $1` CPU / minimal RTX 5090) |
| **§3.6 Ledger Polling** (60s accrual poll) | Read billing / pod status | **Key 1 (`Read Only`)** | Controller / `/api/schedules` | `$0.00` |
| **§3.6 Teardown / Kill-Switch** | Immediate drain -> stop/terminate -> zero-storage check | **Key 2 (`Restricted` Pods `Read/Write`)** | **Dion only** | Stops spend immediately |
| **§3.4 Data-Plane Inference** | Per-project bearer token over TLS 1.2+ (`/v1/chat/completions`, `/v1/models`, `/health`) | Separate per-project data-plane key (rotated at teardown) | Opted-in project dispatch only | Bounded by `$18` breaker / `$20` wallet |

---

## 5. Remaining CEO Gates (Before Any Dollar Is Spent)

| Gate | Requirement | Owner | Status |
| --- | --- | --- | --- |
| **`G0-C` Opt-In Repo & Data Policy** | Confirm RunPod ToS (training-data/retention/subprocessors) and explicitly designate which non-sensitive repos may opt in (`relay_opt_in: true`; default deny) | **CEO (Dion)** | Pending |
| **`G0-D` Human Key Creation (`wp-9jw`)** | Dion opens/verifies account, funds prepaid `$20` wallet (auto-recharge OFF), creates Key 1 (`Read Only`) and — only when ready for G2 — Key 2 (`Restricted` Pods `Read/Write`) | **CEO (Dion)** | Pending |
| **`Phase 4 wp-1j5.9` Spend Sign-Off** | Explicit CEO approval after G0-E / G1 / G2 / G3 pass before any live RTX 5090 workload dispatch | **CEO (Dion)** | Pending |

## 6. Live Fields Honestly Deferred to G2 (`observed = 0`)
- `control_plane.provision.cold_start_observed_s` (actual pod boot / pull / model-load timing)
- `control_plane.provision.region_availability` (live per-region RTX 5090 stock)
- `control_plane.stop_terminate.restart_warmth` (warm-start latency after stop)
- `request_path_topology.runtime.driver` / exact CUDA version (`nvidia-smi` check: R580+ / CUDA 13 vs CUDA 12.8 fallback trigger)
- `data_plane.streaming.sse_support` & `client_disconnect_aborts` (`G0-R5 <= 2.0s` cancel release canary)
