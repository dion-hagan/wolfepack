# M4 MacBook LAN Compute Node Setup Guide

> **Canonical guide note (v1.5.0, `wp-pi2.4`):** the hardware-neutral **Bring Your Own Compute (Local & LAN) Setup Guide** now lives at [`docs/specs/compute-nodes-setup.md`](compute-nodes-setup.md). This document is preserved as the **Apple M4 Pro · 48 GB Reference Hardware Example** for that unified pool — all historical M4 details below remain accurate for this profile. Launcher note: `scripts/compute-server.py` (hardware-neutral) replaces `scripts/m4-lan-server.py`, which is kept only as a thin backward-compatible wrapper.

- **Bead:** `wp-1j5.11` (P1, parent epic `wp-1j5`)
- **Default / Primary Target Profile:** **Apple M4 Pro · 48 GB unified memory** (`Qwen4-35B-A3B` 4-bit, `65536`–`98304` context, `--max-slots 2`)
- **Role:** Secondary LAN inference node (macOS Apple Silicon; primary target M4 Pro 48 GB, portable across 32–64 GB unified memory) paired with the primary Windows RTX 5090 host (Basalt `:8085`)
- **Status:** Setup guide & operator tooling (zero hardcoded IPs, tokens, or personal data)
- **Companion scripts:** `scripts/lan-node.py`, `scripts/m4-lan-server.py`, `scripts/lan-node-probe.py`, `scripts/bench-lan-vs-5090.py`

---

## 1. Purpose & Architecture

An **Apple M4 Pro with 48 GB unified memory** is the **Default / Primary Target Profile** for this node — paired as a quiet, low-wattage secondary compute node on the same LAN or Tailscale tailnet as the Windows RTX 5090 workstation. The sizing table below keeps 32 GB and 64 GB configurations intact for portability across other M4-series MacBooks.

```text
+-----------------------------------+          LAN / Tailscale (RFC1918 / 100.64.0.0/10)          +-----------------------------------+
|  Windows Host (Primary Compute)   |  -------------------------------------------------------->  |  M4 MacBook (Secondary Compute)   |
|  RTX 5090 32 GB VRAM              |          HTTP + Bearer $WOLFEPACK_LAN_M4_TOKEN              |  32 / 48 / 64 GB Unified Memory   |
|  Basalt :8085 (4 slots, Qwen4)    |  <--------------------------------------------------------  |  llama-server / mlx-lm :8086      |
+-----------------------------------+          /v1/models, /v1/chat/completions, /v1/messages     +-----------------------------------+
```

**Design rules:**
- **Fail-closed networking:** bind strictly to a Tailscale IP (`100.64.0.0/10`) or private RFC1918 LAN IP (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`). `scripts/m4-lan-server.py` defaults to `127.0.0.1` and refuses `0.0.0.0` unless explicitly overridden.
- **No swap thrash:** Apple Silicon unified memory is shared between macOS, WindowServer, model weights, and KV cache. Respect the concurrency caps below (`1` slot on 32 GB, `1–2` slots on 48–64 GB).
- **Bearer auth from OS secret store or env only:** store the shared token in macOS Keychain, Windows User Environment, or `WOLFEPACK_LAN_M4_TOKEN`. Never commit it, echo it, write it to `lan-node.json`, or pass it in URLs.

### Zero-Flag `howl node` Workflow (`wp-1j5.14`)

After one-time setup, every command reads non-secret defaults from `~/.wolfepack/lan-node.json` (falling back to enabled `lan_compute` entries in `~/.wolfepack/remote-nodes.json`):

```bash
# 1. Auto-detect Tailscale IPv4 & ~/models/*.gguf and save non-secret defaults
howl node init

# 2. Generate token into macOS Keychain / Windows HKCU env (prints sha256 fingerprint only)
howl node token generate
howl node token send <tailscale-peer>   # optional: Taildrop 0600 envelope, auto-wiped
howl node token import                  # on the receiving machine

# 3. Start the M4 Pro server with zero flags (optional --caffeinate on macOS)
howl node serve --caffeinate

# 4. Probe, benchmark, and check status with zero flags
howl node probe
howl node bench
howl node status
```

Direct stdlib Python equivalents: `python scripts/lan-node.py`, `python scripts/m4-lan-server.py`, `python scripts/lan-node-probe.py`, and `python scripts/bench-lan-vs-5090.py`.

---

## 2. Unified Memory Sizing Table (32 GB / 48 GB / 64 GB)

Apple Silicon shares RAM between the OS (~6–8 GB reserved), model weights, and KV cache. Keep ~15–20% headroom so macOS never pages GPU allocations to SSD swap.

| Unified Memory | Typical Chip / Bandwidth | Recommended Primary Model | Lightweight Fallback | Weight Footprint (4-bit) | KV-Safe Context Ceiling | Recommended Concurrency |
| --- | --- | --- | --- | --- | --- | --- |
| **32 GB** | M4 (~120 GB/s) / M4 Pro (~273 GB/s) | `Qwen4-35B-A3B` (4-bit MLX / `Q4_K_M` GGUF) — ~3B active params | `Qwen3-14B` / `Qwen2.5-Coder-14B` (4-bit MLX or `Q4_K_M`) | ~20–22 GB (35B-A3B) / ~9–10 GB (14B) | **`32k–64k`** (`32768` safest for 35B-A3B; `65536` for 14B) | **`1` slot** (`--max-slots 1`) |
| **48 GB (Default / Primary)** | **Apple M4 Pro (~273 GB/s)** / M4 Max (~410 GB/s) | `Qwen4-35B-A3B` (4-bit MLX / `Q4_K_M` GGUF) or `Qwen3-32B` (4-bit) | `Qwen2.5-Coder-32B` (4-bit MLX / `Q4_K_M`) or 24B class | ~20–22 GB | **`65536`–`98304`** (`65536` default; `98304` safe single/dual tuned; `131072` with quantized KV) | **`2` slots** (`--max-slots 2` default with `65536`–`98304` total ctx) |
| **64 GB** | M4 Max (~410–546 GB/s) | `Qwen4-35B-A3B` (4-bit MLX / `Q4_K_M` GGUF) or `Qwen3-32B` / `Qwen2.5-Coder-32B` (4-bit) | `Qwen2.5-Coder-32B` (Q6_K) when prioritizing precision | ~20–28 GB | **`64k–128k`** (`131072` comfortable with `-fa on`) | **`1–2` slots** (`--max-slots 2` max to avoid swap thrash) |

**Notes:**
- **MoE vs dense:** `Qwen4-35B-A3B` activates ~3B parameters per token, delivering noticeably higher decode tok/s than dense 32B models on memory-bandwidth-bound Apple Silicon.
- **Swap rule of thumb:** if `memory_pressure` drops below `15%` free or swap usage climbs during a 2-slot run, immediately drop back to `--max-slots 1` or halve `--ctx`.
- **Context split:** in `llama.cpp` (`llama-server`), `-c` is the **total** KV cache shared across `-np` slots. For 2 slots each needing 32k context, pass `--ctx 65536 --max-slots 2`.

---

## 3. Engine Comparison & Setup Commands

| Engine | Best For | OpenAI API (`/v1/chat/completions`, `/v1/models`) | Anthropic API (`/v1/messages`) | Native Multi-Slot Cap | Bearer Auth Flag |
| --- | --- | --- | --- | --- | --- |
| **Option A: `mlx-lm`** | Peak Apple Silicon Metal memory-bandwidth speed | Yes | No (proxy required) | Single-request oriented | No (protect via Tailscale / reverse proxy) |
| **Option B: `llama.cpp` (`llama-server`)** | **Recommended default** — multi-slot control + OpenAI/Anthropic parity | Yes | Yes (recent builds) | Yes (`-np 1` or `-np 2`) | Yes (`--api-key`) |
| **Option C: `ollama`** | Simplest zero-config fallback | Yes | Limited / version-dependent | Yes (`OLLAMA_NUM_PARALLEL`) | No (protect via Tailscale / firewall) |

### Option A — `mlx-lm` / `mlx_lm.server` (Apple Silicon Speed)

```bash
# Install into a dedicated virtualenv
python3 -m venv ~/.venvs/mlx-lm
source ~/.venvs/mlx-lm/bin/activate
pip install --upgrade pip mlx-lm

# Preview exact launch command (dry run, zero network/bind)
python3 scripts/m4-lan-server.py \
  --engine mlx-lm \
  --model mlx-community/Qwen4-35B-A3B-4bit \
  --host "<M4_LAN_OR_TAILSCALE_IP>" \
  --port 8086 \
  --max-slots 1 \
  --ctx 65536 \
  --dry-run
```

> **Note:** `mlx_lm.server` excels at single-stream Metal decode throughput, but does not enforce bearer auth or explicit `-np` slot caps natively in every release. Run it behind Tailscale ACLs or a local bearer-auth proxy (e.g., Caddy) before binding outside `127.0.0.1`.

### Option B — `llama.cpp` `llama-server` (Recommended for Parity & Slots)

```bash
# Install llama.cpp via Homebrew (Metal enabled by default on Apple Silicon)
brew install llama.cpp

# Set the bearer token in the shell environment (never commit or echo it)
read -rs WOLFEPACK_LAN_M4_TOKEN
export WOLFEPACK_LAN_M4_TOKEN

# Preview exact launch command for Default / Primary Target Profile:
# Apple M4 Pro (48 GB unified memory) — Qwen4-35B-A3B 4-bit, 65536-98304 ctx, --max-slots 2
python3 scripts/m4-lan-server.py \
  --engine llama-cpp \
  --model "$HOME/models/Qwen4-35B-A3B-Q4_K_M.gguf" \
  --host "<M4_LAN_OR_TAILSCALE_IP>" \
  --port 8086 \
  --max-slots 2 \
  --ctx 65536 \
  --auth-token-env WOLFEPACK_LAN_M4_TOKEN \
  --dry-run
```

Key flags applied by `scripts/m4-lan-server.py` (defaults tuned for **Apple M4 Pro · 48 GB unified memory**):
- `-np <1|2>`: explicit parallel slot cap (default `2` via `DEFAULT_MAX_SLOTS=2`, clamped to `1..2`)
- `-c <ctx>`: explicit KV-safe context ceiling (default `65536` via `DEFAULT_CTX=65536`; `65536`–`98304` recommended on M4 Pro 48 GB)
- `-fa on`: Flash Attention enabled to reduce KV memory overhead
- `--api-key`: reads from `$WOLFEPACK_LAN_M4_TOKEN` (redacted in `--dry-run` output)

### Option C — `ollama` (Simplest Zero-Config Fallback)

```bash
brew install ollama
ollama pull qwen3:14b   # or another 4-bit model sized per Section 2

python3 scripts/m4-lan-server.py \
  --engine ollama \
  --model qwen3:14b \
  --host "<M4_LAN_OR_TAILSCALE_IP>" \
  --port 11434 \
  --max-slots 2 \
  --ctx 32768 \
  --dry-run
```

Environment variables configured:
- `OLLAMA_HOST=<host>:<port>`
- `OLLAMA_NUM_PARALLEL=<1|2>`
- `OLLAMA_KEEP_ALIVE=30m`

---

## 4. Network & Security Hygiene

1. **Bind strictly to private interfaces:**
   - Preferred: Tailscale IP inside `100.64.0.0/10` (or MagicDNS `*.ts.net`).
   - Alternative: trusted home RFC1918 LAN IP (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`).
   - **Never bind to `0.0.0.0` on public or untrusted Wi-Fi.** The launcher refuses `0.0.0.0` / `::` unless `--allow-wildcard` is explicitly passed.
2. **macOS Application Firewall & `pf`:**
   - Enable macOS Firewall: **System Settings → Network → Firewall → On**.
   - Keep **Stealth Mode** enabled when traveling.
   - If you restrict inbound traffic with `pf`, allow TCP port `8086` only from the Windows workstation's Tailscale/LAN IP or interface (`utun*` for Tailscale).
3. **Token hygiene:**
   - Store the bearer token only in `WOLFEPACK_LAN_M4_TOKEN` (or your OS keychain loaded into that env var).
   - Never commit tokens to git, paste them into PRs/Beads, or embed them in URLs.
   - `scripts/lan-node-probe.py` redacts `Authorization` headers and prints only a SHA-256 fingerprint prefix (`sha256:<12-hex>`).
4. **Power & thermal steadiness (optional):**
   - Keep the MacBook on AC power during benchmarks to avoid battery throttling.
   - Use `python3 scripts/m4-lan-server.py --caffeinate` (wraps launch with `caffeinate -i -s` on macOS) during unattended runs so idle sleep does not interrupt long requests.

---

## 5. Verification & Benchmarking from the Windows RTX 5090 Host

Run these commands from the repo root on the Windows host. Always start with `--dry-run` to confirm the plan before sending live requests.

### Step 1 — Probe the M4 endpoint (`scripts/lan-node-probe.py`)

```powershell
# Export bearer token in the current PowerShell session (not saved to git)
$env:WOLFEPACK_LAN_M4_TOKEN = "<your-generated-token>"

# Zero-network dry run
python scripts/lan-node-probe.py `
  --url "http://<M4_LAN_OR_TAILSCALE_IP>:8086" `
  --auth-token-env WOLFEPACK_LAN_M4_TOKEN `
  --check-anthropic `
  --dry-run

# Live probe (OpenAI /v1/models + tiny /v1/chat/completions ping + /v1/messages check)
python scripts/lan-node-probe.py `
  --url "http://<M4_LAN_OR_TAILSCALE_IP>:8086" `
  --auth-token-env WOLFEPACK_LAN_M4_TOKEN `
  --check-anthropic `
  --json
```

### Step 2 — Run the matched 5090 vs M4 micro-benchmark (`scripts/bench-lan-vs-5090.py`)

```powershell
# Zero-network dry run showing the 3-prompt coding/review suite & slot matrix
python scripts/bench-lan-vs-5090.py `
  --local-url "http://127.0.0.1:8085" `
  --lan-url "http://<M4_LAN_OR_TAILSCALE_IP>:8086" `
  --lan-auth-token-env WOLFEPACK_LAN_M4_TOKEN `
  --slots 1,2 `
  --dry-run

# Live matched benchmark (outputs Markdown scorecard + writes JSON artifact)
python scripts/bench-lan-vs-5090.py `
  --local-url "http://127.0.0.1:8085" `
  --lan-url "http://<M4_LAN_OR_TAILSCALE_IP>:8086" `
  --lan-auth-token-env WOLFEPACK_LAN_M4_TOKEN `
  --slots 1,2 `
  --out docs/specs/m4-vs-5090-latest.md
```

The benchmark reports:
- **TTFT (ms)** — time to first token
- **Decode tok/s** — output tokens per second
- **Total wall-clock (ms)** — end-to-end suite time
- **2-slot vs 1-slot degradation ratio** — verifies whether unified memory stays swap-free under 2 concurrent requests

---

## 6. Quick Troubleshooting

| Symptom | Likely Cause | Fix |
| --- | --- | --- |
| `lan-node-probe.py` exits `2` (`SSRF`) | URL uses a public IP, `169.254.x.x`, `file://`, or `0.0.0.0` | Use the M4's Tailscale (`100.64.0.0/10`) or RFC1918 LAN IP |
| `401 Unauthorized` on `/v1/models` | `WOLFEPACK_LAN_M4_TOKEN` mismatch | Confirm the same token env var is set on both M4 and Windows host |
| Sudden drop to `<5 tok/s` at 2 slots | Unified-memory swap thrash | Lower `--max-slots 1` or halve `--ctx` (check `memory_pressure` on macOS) |
| `/v1/messages` returns `404` | Engine is `mlx-lm` or older `llama.cpp` | Expected on `mlx-lm`; use `llama-server` for native Anthropic surface parity |
| Connection refused from Windows | M4 bound to `127.0.0.1` or blocked by macOS Firewall | Pass explicit LAN/Tailscale `--host` and allow port `8086` in Firewall/`pf` |

---

## 7. WolfeDen Settings & Live Spillover (`wp-1j5.13`)

Once the M4 Pro server passes `scripts/lan-node-probe.py`, register it in WolfeDen under **Settings → Compute Nodes** (stored in `~/.wolfepack/remote-nodes.json`, default-off until enabled):

- **Node class:** `lan_compute` (`$0` local compute; **rented cloud GPUs remain 100% spend-locked** with `RENTED_GPU_SPEND_LOCKED = True`).
- **Base URL:** private LAN / Tailscale URL only (`http://<M4_LAN_OR_TAILSCALE_IP>:8086`, `*.ts.net`, or `*.local`). Public IPs, cloud metadata endpoints, and non-`http(s)` schemes are rejected fail-closed.
- **Auth token env var:** set `credential_env_ref` to `WOLFEPACK_LAN_M4_TOKEN` (never paste the literal token into `remote-nodes.json`). The token is injected as `Authorization: Bearer <token>` strictly post-scrub and redacted from all logs, stderr, and run metadata.
- **Max slots:** hard-capped at `<= 2` active `lan-m4` Pups per node to prevent Apple Silicon unified-memory swap thrash.

### Automatic Fallback Order

When running via `howl run`:

1. **Primary (`$0`):** Windows RTX 5090 `local-basalt` (2B + 2R = 4 slots).
2. **Spillover (`$0`):** Enabled Apple M4 Pro `lan_compute` node (`--model lan-m4` explicit, or automatic when 5090 slots are full).
3. **Fallback (`$0`):** Native Antigravity Gemini 4 Helium (`helium`), then local queue / configured cloud chain if explicitly opted in.

### Circuit-Breaker & Offline Safety

- Before dispatching to `lan-m4`, both Python (`remote_basalt_adapter.select_lan_compute_spillover_target`) and Go (`howl` `SelectLANComputeSpillover`) run a fast **2-second** health probe (`GET /health`, falling back to `GET /v1/models` on `404`).
- After **2 consecutive failures** (sleeping MacBook, lid closed, Wi-Fi drop, timeout), the per-node circuit-breaker opens for a **60-second cooldown** so Pups fall back immediately to `$0 helium` without stalling.

### Workload Exclusions (Security Boundary)

Tasks tagged with or matching any of the following are **never** routed to `lan_compute` and fall back off-node:
`P0`, `security`, `auth`, `oauth`, `billing`, `payment`, `stripe`, `secret`, `credentials`, `cve`, `rbac`, `migration`, `tier-3`.

### Explicit Launch

```powershell
$env:WOLFEPACK_LAN_M4_TOKEN = "<your-generated-token>"
howl run --model lan-m4 --role pup --label "docs-cleanup" --task "..."
```

