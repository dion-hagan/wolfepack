# Bring Your Own Compute (Local & LAN) Setup Guide

- **Bead:** `wp-pi2.4` (v1.5.0 Phase 4 — CI copy-hygiene gate & Bring Your Own Compute guide)
- **Status:** Canonical hardware-neutral setup guide for the unified compute pool (WolfePack v1.5.0)
- **Reference Hardware Example:** [`docs/specs/m4-macbook-lan-compute-setup.md`](m4-macbook-lan-compute-setup.md) (Apple M4 Pro · 48 GB profile, historical details preserved)
- **Companion scripts:** `scripts/lan-node.py`, `scripts/compute-server.py`, `scripts/lan-node-probe.py`, `scripts/bench-lan-vs-5090.py`
- **Superseded:** `scripts/m4-lan-server.py` is kept only as a thin backward-compatible wrapper around `scripts/compute-server.py`

---

## 1. Overview — the Unified Compute Pool

WolfePack v1.5.0 treats every machine you own as one **unified compute pool**. There is no hardcoded hardware target: a desktop GPU, a laptop, a mini-PC, or no local GPU at all are all supported first-class shapes.

**Pool membership** is described by two orthogonal fields:

- **`location`** (`local` | `lan`): `local` means the node runs on the same machine as WolfeDen (loopback-only); `lan` means another machine reachable over your private LAN or Tailscale tailnet. It is auto-derived from the configured host when omitted, and an explicit `--location` flag always wins.
- **`node_class`** (`lan_compute` | `rented_gpu`): `lan_compute` nodes are `$0` machines you own. `rented_gpu` nodes (rented cloud GPUs) are **permanently spend-locked** (`RENTED_GPU_SPEND_LOCKED = True`) and are never eligible for automatic spillover.

**Zero-GPU / cloud-only support:** a machine with no usable GPU simply registers **0 local nodes** and runs in **Cloud/Subscription Mode** (Claude / Neon / Codex packs, with `helium` spillover when quota runs low). Nothing in the pool requires local hardware.

**Hardware auto-detect** (`howl node init` → `detect_local_hardware()`) probes, in order:

| Platform | Probe | Result |
| --- | --- | --- |
| Apple Silicon (macOS) | `sysctl -n hw.memsize`, `sysctl -n machdep.cpu.brand_string` | unified-memory profile, `mlx-lm`/`llama-cpp` sizing |
| NVIDIA | `nvidia-smi --query-gpu=name,memory.total` | VRAM profile; ≥28 GB → `basalt` (4 slots), smaller → `vllm` (2 slots) |
| AMD | `rocm-smi`, falling back to `vulkaninfo --summary` | VRAM/unified profile, `llama-cpp` sizing |

Every probe runs with `shell=False` and a 3-second timeout; unknown hardware falls back to hardware-neutral defaults (`llama-cpp`, 2 slots, `65536` ctx).

**Config files** (never contain secrets):

- `~/.wolfepack/lan-node.json` — saved non-secret defaults for the zero-flag `howl node` workflow.
- `~/.wolfepack/remote-nodes.json` — the registered node registry (WolfeDen **Settings → Compute Nodes**), with `lan_compute` entries default-off until enabled.

---

## 2. Quick Start (Zero-Flag Workflow)

After one-time setup, every command reads saved non-secret defaults (falling back to enabled `lan_compute` entries in `remote-nodes.json`):

```bash
# 1. Auto-detect hardware, pick engine/slots/ctx, save non-secret defaults
howl node init

# 2. Move the bearer token through the OS secret store only
howl node token generate            # prints a sha256 fingerprint, never the raw token
howl node token send <tailscale-peer>   # optional: Taildrop 0600 envelope, auto-wiped
howl node token import              # on the receiving machine (verifies fingerprint)
howl node token status              # presence + fingerprint + source, never the token

# 3. Start the server (hardware-neutral launcher: scripts/compute-server.py)
howl node serve                     # add --caffeinate on macOS for unattended runs

# 4. Verify, benchmark and monitor
howl node probe                     # /health + /v1/models + tiny completions ping
howl node bench                     # matched local-vs-node micro-benchmark scorecard
howl node status                    # config, token status and live health in one view
```

Direct stdlib-Python equivalents (no Go build needed):

```bash
python scripts/lan-node.py init
python scripts/compute-server.py            # replaces scripts/m4-lan-server.py (thin wrapper)
python scripts/lan-node-probe.py
python scripts/bench-lan-vs-5090.py
```

`scripts/m4-lan-server.py` still works for existing callers and delegates every flag to `scripts/compute-server.py`; new code should call `compute-server.py` (or `howl node serve`) directly.

---

## 3. Engine Support Matrix

Seven engines are supported hardware-neutrally (`scripts/lan-node.py` `ENGINES`):

| Engine | Best for | API surfaces | Slot model | Bearer auth |
| --- | --- | --- | --- | --- |
| `llama-cpp` (default) | Parity + explicit slot control on any OS (`llama-server`) | OpenAI `/v1/chat/completions`, `/v1/models`; Anthropic `/v1/messages` (recent builds) | slot-splitting (`-np` shares the total `-c` KV cache) | yes (`--api-key`) |
| `mlx-lm` | Peak Metal decode throughput on Apple Silicon | OpenAI (via `mlx_lm.server`) | single-stream oriented | no native flag — protect via Tailscale ACLs or a local bearer proxy |
| `basalt` | NVIDIA ≥28 GB VRAM workstations (Quality preset) | OpenAI + Anthropic | paged-KV (independent KV per slot) | yes |
| `vllm` | Throughput-focused NVIDIA serving (Performance preset) | OpenAI | paged-KV, continuous batching | yes |
| `ollama` | Simplest connect-existing fallback | OpenAI (`:11434`) | `OLLAMA_NUM_PARALLEL` | no native flag — protect via Tailscale / firewall |
| `lmstudio` | Connect an existing LM Studio server | OpenAI (`:1234`) | per LM Studio settings | no native flag — protect via Tailscale / firewall |
| `openai-compat` | Any server exposing `/v1/chat/completions` | OpenAI | server-dependent | per server |

**Slot-splitting vs paged-KV** matters for sizing: `llama-cpp`, `mlx-lm`, `ollama` and `lmstudio` share one context window across all slots (`-c` is the **total** KV cache), while `basalt` and `vllm` give each slot an independent paged KV pool.

### Connect Existing Server flow

For a server that is already running (Ollama, LM Studio, a manual `llama-server`, or any `openai-compat` endpoint), use WolfeDen **Settings → Compute Nodes** and pick a **starter preset** — each one-click preset auto-fills engine, port, slots and context:

| Preset | Engine | Port | Slots | Context |
| --- | --- | --- | --- | --- |
| Custom / Auto-Detect | `llama-cpp` | 8086 | 2 | 65536 |
| Apple Silicon · 48 GB | `llama-cpp` | 8086 | 2 | 98304 |
| Mac Studio · 128 GB+ | `llama-cpp` | 8086 | 4 | 131072 |
| NVIDIA GPU · 24 GB | `vllm` | 8000 | 2 | 65536 |
| NVIDIA GPU · 32 GB+ | `basalt` | 8085 | 4 | 131072 |
| AMD Unified · 64–128 GB | `llama-cpp` | 8086 | 3 | 98304 |
| Connect Existing: Ollama | `ollama` | 11434 | 2 | 65536 |
| Connect Existing: LM Studio | `lmstudio` | 1234 | 2 | 65536 |

Set the credential **env var name** (never the literal token) in `credential_env_ref`, run `howl node probe` (or the UI probe), then enable the node.

---

## 4. Node-Agnostic Routing

`howl run --model <selector>` (and the Python adapter) accept the node-agnostic compute grammar:

| Selector | Meaning |
| --- | --- |
| `local` / `local-primary` | highest-priority local engine (Basalt or vLLM) |
| `lan` / `lan-pool` | best healthy `$0` `lan_compute` node, least loaded first |
| `node:<node_id>` | strict pin to one registered node (never falls back silently) |
| `node:<node_id>/<model>` | strict pin plus an explicit served-model id |
| `lan-m4[/<model>]` | **deprecated compat alias**; softly prefers the `m4-pro-48g` node, then pool order |

Examples:

```bash
howl run --model local --role pup --label "docs-cleanup" --task "..."
howl run --model lan --role reviewer --label "pr-review" --task "..."
howl run --model node:studio-128g/qwen4-35b-a3b --role pup --label "deep-context" --task "..."
```

The grammar is **routing only**. It never bypasses:

- the fail-closed SSRF guard (§6),
- the P0/security/auth/billing workload block (§6),
- the per-node slot cap (§5),
- the health probe and circuit breaker,
- `RENTED_GPU_SPEND_LOCKED`.

**Circuit breaker:** before dispatch, a fast 2-second health probe (`GET /health`, falling back to `GET /v1/models` on 404) runs per node. After 2 consecutive failures (sleeping machine, lid closed, Wi-Fi drop, timeout) the per-node breaker opens for a 60-second cooldown so Pups fall back to `$0` Helium without stalling.

**Workload exclusions (security boundary):** tasks tagged or matching `P0`, `security`, `auth`, `oauth`, `billing`, `payment`, `stripe`, `secret`, `credentials`, `cve`, `rbac`, `migration`, or `tier-3` are **never** routed to a compute node; they fall back off-node.

---

## 5. Slot Sizing, Context & Memory Advisories

- **Hard ceiling:** `max_slots` is clamped to **`1..16`** per node (`MAX_SLOTS_CEILING`), with an advisory warning when a value is clamped. The auto-detected default is 2.
- **Memory advisories (memory-aware sizing):** when a known `memory_gb` makes the estimated KV cache tight, the launcher and the Compute Nodes UI emit one of `healthy` / `tight` / `swap_risk` / `unknown`. Advisories never fail a launch — they tell you to drop a slot or halve the context.
- **Slot-splitting engines** (`llama-cpp`, `mlx-lm`, `ollama`, `lmstudio`): `-c`/`context_length` is the **total** KV cache shared across slots. Two slots each needing 32k → `--ctx 65536 --max-slots 2`.
- **Paged-KV engines** (`basalt`, `vllm`): each slot gets an independent KV pool, so total KV scales with slots.

Sizing guidance by memory class (keep ~15–20% headroom so the OS never swaps GPU allocations):

| Memory class | Typical hardware | Slots | Context guidance |
| --- | --- | --- | --- |
| 24 GB | mid-range desktop GPU | 1–2 | 32k–64k total |
| 32 GB | high-end desktop GPU (NVFP4 35B-A3B class) | 2–4 (2B+2R) | 64k–128k; 256k with paged-KV Basalt |
| 48 GB unified | Apple Silicon laptop/mini | 2 | 64k–96k total |
| 64–128 GB unified | Mac Studio / AMD Strix Halo class | 3–4+ | 96k–128k+ |

**Swap rule of thumb:** if memory pressure drops below ~15% free or swap usage climbs during a multi-slot run, immediately drop to fewer slots or halve `--ctx`.

---

## 6. Security Invariants

These hold for every engine, node class and selector, and fail **closed**:

1. **Fail-closed SSRF guard.** Bind hosts and node URLs are validated against an allow-list: loopback (`127.0.0.1`, `::1`, `localhost`), RFC1918 (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`), Tailscale CGNAT (`100.64.0.0/10`), and `*.ts.net` / `*.local` names. Public IPs, link-local/cloud-metadata (`169.254.x.x`), ULA, octal/hex/decimal-encoded hosts (`0177.0.0.1`, `0x7f.0.0.1`, `2130706433`, `127.1`), `file://` and any non-`http(s)` scheme are rejected. Wildcard binds (`0.0.0.0`, `::`) require an explicit `--allow-wildcard` and print a warning.
2. **`location=local` is loopback-only.** A `local` node must use a loopback host; the validator refuses a `local` node pointed at a LAN/Tailscale address (use `location=lan` for those).
3. **OS-secret-only bearer tokens.** Tokens are stored and read **only** from the OS secret store (macOS Keychain, Windows HKCU User env via `winreg`) or the process environment (`WOLFEPACK_LAN_M4_TOKEN` by default). Raw tokens are never persisted to `lan-node.json` / `remote-nodes.json` (stray secret keys are stripped on read), never printed (`--dry-run` / `--json` show `--api-key [REDACTED]` plus a `sha256:` fingerprint), and never passed in URLs. Token transfer uses a fingerprint-verified envelope (Taildrop `send`/`import`) whose temp file is wiped.
4. **Rented GPUs stay spend-locked.** `rented_gpu` nodes carry `RENTED_GPU_SPEND_LOCKED = True`: they are excluded from every automatic spillover path, require HTTPS for non-loopback hosts, and dispatch attempts raise a spend-lock error. Only `$0` `lan_compute` nodes accept spill.
5. **P0/security/billing hard-block.** The workload exclusion list in §4 (P0, security, auth, oauth, billing, payment, stripe, secret, credentials, cve, rbac, migration, tier-3) is enforced in both the Python and Go routing layers; no selector can override it.
6. **Redaction everywhere.** `Authorization` headers, live tokens and credential-shaped config keys are redacted from logs, stderr and run metadata; probes print only a SHA-256 fingerprint prefix.

---

## 7. Reference Hardware Examples

> The pool is hardware-neutral; these are example starting points, not requirements. Pick the closest starter preset in **Settings → Compute Nodes** and tune to your own memory.

| Example profile | Engines & ports | Slots | Context | Notes |
| --- | --- | --- | --- | --- |
| **Desktop NVIDIA workstation** (e.g. RTX 5090 32 GB) | `basalt` `:8085` / `vllm` `:8100` | 4 (2B+2R) | 256k / 64k | Primary `$0` local compute; Quality (Basalt) / Performance (vLLM) presets. |
| **Apple Silicon laptop over Tailscale** (e.g. Apple M4 Pro · 48 GB) | `llama.cpp` / `mlx-lm` `:8086` | 2 | 64k–96k | Quiet `$0` LAN spillover. Full profile guide: [`docs/specs/m4-macbook-lan-compute-setup.md`](m4-macbook-lan-compute-setup.md). |
| **High-memory unified workstation** (e.g. Mac Studio 128 GB+ / AMD Strix Halo 64–128 GB) | `llama.cpp` `:8086` | 3–4+ | 96k–128k | Unified memory fits larger KV pools; watch swap headroom at 4 slots. |
| **Mid-range GPU** (e.g. NVIDIA RTX 4090 24 GB) | `vllm` / Ollama / LM Studio | 2 | 64k | Great LAN node or secondary local engine. |
| **Zero-GPU / cloud-only laptop** | — (no local node) | 0 | — | Cloud/Subscription Mode: Claude / Neon / Codex with `helium` spillover. |

---

## 8. Quick Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `howl node probe` exits `2` (SSRF) | URL uses a public IP, `169.254.x.x`, `file://`, or `0.0.0.0` | Use the node's Tailscale (`100.64.0.0/10`) or RFC1918 LAN IP |
| `401 Unauthorized` on `/v1/models` | Token env var mismatch between host and node | Confirm the same `WOLFEPACK_LAN_M4_TOKEN` (or your custom env name) is set on both machines via `howl node token status` |
| Sudden drop to `<5 tok/s` at 2+ slots | Memory/VRAM swap thrash | Drop `--max-slots` or halve `--ctx`; check the memory advisory output |
| `/v1/messages` returns `404` | Engine is `mlx-lm` or an older `llama.cpp` | Expected on `mlx-lm`; use `llama-server` for Anthropic-surface parity |
| Connection refused from the host | Node bound to `127.0.0.1` or blocked by the OS firewall | Pass an explicit LAN/Tailscale `--host` and allow the port in the firewall |
| Runs never spill to the node | Node disabled, asleep, or breaker open | Enable it in **Settings → Compute Nodes**; a sleeping machine trips the 60-second breaker after 2 failed probes — wait out the cooldown |