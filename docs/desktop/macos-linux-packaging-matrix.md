# macOS Universal, Signing/Notarization & Linux Packaging Matrix (`wp-kzl.3`)

> **Status:** M2 Engineering Runbook & Feasibility Matrix (Slice 2B of Bead `wp-kzl.3`, parent epic `wp-kzl`)
> **Architecture RFC:** `docs/specs/desktop-packaging-and-mobile-companion-rfc.md`
> **Config Sources:** `packages/desktop/electron-builder.yml`, `packages/desktop/build/entitlements.mac.plist`, `packages/desktop/package.json`, `packages/desktop/src/platform.js`
> **Credential Policy:** Zero real Apple Developer credentials, Team IDs, certificates, or private keys live in this repository. All signing and notarization inputs are supplied exclusively via CI or operator environment variables at release time.

---

## 1. Platform Packaging Matrix

WolfeDen Desktop uses a thin Electron shell (`packages/desktop/`) configured by `packages/desktop/electron-builder.yml` (`appId: dev.wolfepack.desktop`, `productName: WolfeDen`, `asar: true`, `compression: normal`). All targets bundle the same `extraResources`: the build-output `howl` binary directory (`../howl/bin` relative to `packages/desktop/`, containing `howl.exe` / `howl` when staged for packaging), `packages/wolfeden` (excluding Python bytecode caches), and `packages/desktop/build` icons (`icon.ico`, `icon.png`).

| Platform | Milestone | Status | Installer / Archive | Arch | Config Section (`electron-builder.yml`) | Artifact Pattern | npm Scripts (`packages/desktop/package.json`) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Windows** | M1 (`wp-kzl.2`) | Shipped (unsigned internal MVP) | NSIS (`oneClick: false`, per-user default, `deleteAppDataOnUninstall: false`) | `x64` | `win`, `nsis` | `${productName}-${version}-win-${arch}-unsigned.${ext}` | `npm run pack:win`, `npm run dist:win` |
| **macOS** | M2 (`wp-kzl.3`) | Config wired; signing/notarization gated | `.dmg` (`internetEnabled: false`) + `.zip` | `universal` (`arm64` + `x64`) | `mac`, `dmg` | `${productName}-${version}-mac-${arch}.${ext}` | `npm run pack:mac`, `npm run dist:mac` |
| **Linux** | M2 (`wp-kzl.3`) | Config wired; VM smoke pending | `AppImage` + `.deb` | `x64`, `arm64` | `linux` | `${productName}-${version}-linux-${arch}.${ext}` | `npm run pack:linux`, `npm run dist:linux` |

### Exact `packages/desktop/package.json` Scripts

Every build script passes `--publish never --config electron-builder.yml` so local and CI verification runs never publish draft releases implicitly:

| Script | Purpose |
| --- | --- |
| `start` | Launch Electron directly against `src/main.js` during development |
| `test` | Run Node's built-in test runner across `packages/desktop/test/` (`node --test test/`) |
| `check` | Syntax-check `src/main.js`, `src/preload.js`, `src/supervisor.js`, `src/splash.js`, and `src/platform.js` |
| `pack:win` | Unpacked Windows NSIS directory build (`--win nsis --dir`) |
| `dist:win` | Full unsigned Windows NSIS installer (`--win nsis`) |
| `pack:mac` | Unpacked macOS universal directory build (`--mac --dir`) |
| `dist:mac` | Full macOS universal `.dmg` and `.zip` build (`--mac`; unsigned locally when signing env vars are unset) |
| `pack:linux` | Unpacked Linux directory build (`--linux --dir`) |
| `dist:linux` | Full Linux `AppImage` and `.deb` build for `x64` and `arm64` (`--linux`) |

> **Target note:** `electron-builder.yml` configures both `dmg` + `zip` under `mac` (with `universal` arch) and both `AppImage` + `deb` under `linux` (with `x64` and `arm64` arches). When packaging a single format or arch ad hoc, invoke `electron-builder` directly with the desired CLI target flags rather than adding unverified script aliases.

---

## 2. macOS Universal Signing & Notarization Runbook (Gate G2 — CEO-Gated)

> **Gate numbering cross-reference:** In `docs/specs/desktop-packaging-and-mobile-companion-rfc.md` (§6.3), **Gate G1** covers Windows Authenticode signing and **Gate G2** covers the Apple Developer Program ($99/yr) required for macOS Developer ID signing, notarization, TestFlight, and App Store distribution. Existing comments in `packages/desktop/electron-builder.yml` and `packages/desktop/build/entitlements.mac.plist` refer to the external signing gate generically as `CEO Gate G1`; both refer to the same CEO Tier-3 spend gate before external GA distribution.

### 2.1 Hardened Runtime Entitlements (`packages/desktop/build/entitlements.mac.plist`)

Both `mac.entitlements` and `mac.entitlementsInherit` in `packages/desktop/electron-builder.yml` point to `build/entitlements.mac.plist` with `mac.hardenedRuntime: true`. Only the minimal five entitlements required for Electron + the local `howl` sidecar are granted:

| Entitlement Key | Value | Why It Is Required & Minimal |
| --- | --- | --- |
| `com.apple.security.cs.allow-jit` | `true` | Required by Electron/Chromium V8 JavaScript JIT under macOS Hardened Runtime. |
| `com.apple.security.cs.allow-unsigned-executable-memory` | `true` | Required by V8/Electron dynamic code generation; no broader `disable-library-validation` flag is granted. |
| `com.apple.security.network.client` | `true` | Allows outbound requests for local health probes, LAN compute nodes, and optional cloud provider checks. |
| `com.apple.security.network.server` | `true` | Allows the supervised `howl den serve` sidecar listener, intended strictly for loopback (`127.0.0.1`) binding by default. |
| `com.apple.security.files.user-selected.read-write` | `true` | Allows saving/loading logs or diagnostics bundles explicitly picked by the user via native file dialogs. |

No camera, microphone, contacts, location, Apple Events automation, arbitrary filesystem, or Team ID keys are included.

### 2.2 Unsigned Local Build Workflow

Internal development and CI structure checks run without Apple Developer credentials because `mac.gatekeeperAssess` is set to `false` in `packages/desktop/electron-builder.yml`:

```bash
cd packages/desktop
npm run check
npm test
npm run pack:mac   # Unpacked universal bundle for inspection
npm run dist:mac   # Unsigned universal .dmg + .zip under dist/
```

On a local Mac, unsigned `.dmg` / `.zip` builds trigger Gatekeeper prompts for other users; they are strictly for internal MVP verification.

### 2.3 Signed & Notarized Release Workflow (CI / Env-Only)

Once **Gate G2** is approved and the CEO provisions signing credentials in protected CI secrets (never committed to git), supply only these environment placeholders at build time:

| Environment Variable | Purpose | Storage |
| --- | --- | --- |
| `APPLE_ID` | Apple Developer account identifier for `notarytool` | Protected CI secret / operator env only |
| `APPLE_TEAM_ID` | 10-character Apple Developer Team ID placeholder | Protected CI secret / operator env only |
| `APPLE_APP_SPECIFIC_PASSWORD` | App-specific password for Apple notarization API | Protected CI secret / operator env only |
| `CSC_LINK` | Path or base64-encoded Developer ID Application PKCS#12 bundle | Protected CI secret (ephemeral runner file) |
| `CSC_KEY_PASSWORD` | Passphrase unlocking `CSC_LINK` | Protected CI secret / operator env only |

Reference signing, notarization, stapling, and Gatekeeper verification sequence on macOS CI (replace `<...>` placeholders at runtime from CI secrets):

```bash
# 1. Build universal DMG and ZIP with electron-builder signing via env vars
cd packages/desktop
npm run dist:mac

# 2. Submit the DMG for Apple notarization and wait for acceptance
xcrun notarytool submit "dist/WolfeDen-<VERSION>-mac-universal.dmg" \
  --apple-id "$APPLE_ID" \
  --team-id "$APPLE_TEAM_ID" \
  --password "$APPLE_APP_SPECIFIC_PASSWORD" \
  --wait

# 3. Staple the notarization ticket onto the DMG for offline Gatekeeper checks
xcrun stapler staple "dist/WolfeDen-<VERSION>-mac-universal.dmg"

# 4. Validate Gatekeeper acceptance and hardened-runtime signature
xcrun stapler validate "dist/WolfeDen-<VERSION>-mac-universal.dmg"
spctl --assess -vv --type open --context context:primary-signature "dist/WolfeDen-<VERSION>-mac-universal.dmg"
spctl --assess -vv --type execute "/Applications/WolfeDen.app"
```

For the `.zip` auto-update artifact, submit it via `xcrun notarytool submit` as well (`stapler` applies to `.dmg`, `.pkg`, and `.app` bundles, not `.zip` archives; zip the stapled `.app` for distribution).

### 2.4 Process Supervision Note (`launchd`)

On macOS, `howl`'s Go orphan-proofing (`childjob_other.go`) is a detach-only no-op. As specified in `docs/specs/desktop-packaging-and-mobile-companion-rfc.md` (§3.2), the M2 macOS installer path closes this gap with a per-user `launchd` LaunchAgent (`~/Library/LaunchAgents/`, `KeepAlive=true`, `RunAtLoad=true`) running `howl den serve` inside the interactive user session so backend processes are never orphaned or run as root.

### 2.5 Hardware Smoke-Test Checklist (macOS `arm64` + `x64`)

Run on clean physical hardware or VMs for both architectures before M2 sign-off:

- [ ] **Architecture slices:** `lipo -archs /Applications/WolfeDen.app/Contents/MacOS/WolfeDen` reports both `arm64` and `x64`.
- [ ] **Offline DMG mount:** Mount the `.dmg` with networking disabled (`dmg.internetEnabled: false`) and drag `WolfeDen.app` to `/Applications`.
- [ ] **Gatekeeper (signed build only, post-G2):** First launch opens cleanly without right-click override; `spctl --assess -vv` reports `accepted`.
- [ ] **Single-instance & menu-bar keep-alive:** Closing the window keeps the process alive (`shouldKeepAliveOnAllWindowsClosed('darwin')` returns `true` in `packages/desktop/src/platform.js`); reopening focuses the existing instance.
- [ ] **Sidecar health & diagnostics:** `howl` resolves from `resources/bin/howl` (or the staged `../howl/bin` build output / `PATH` per `formatHowlBinaryCandidates`), `/api/health` returns `200`, and logs resolve to `~/Library/Logs/WolfeDen` (falling back to `~/.wolfepack/logs` if only that directory exists).
- [ ] **Orphan check:** Force-quit the supervisor; confirm the `launchd` LaunchAgent relaunches cleanly and leaves no stale backend bound to `:4100`.
- [ ] **Architecture smoke:** Verify native `arm64` execution on **Apple M4 Pro** (no Rosetta translation) and Intel `x64` boot + UI rendering parity on an `x64` macOS target.

---

## 3. Apple Silicon Local Inference Integration & Setup

In `packages/desktop/src/platform.js`, `detectLocalInferenceHint()` assigns deterministic backend recommendations with zero shell execution:

- `platform === "darwin"` and `arch === "arm64"` (or `aarch64`) → `backend: "apple-silicon-metal"`, `recommendedEngine: "mlx / llama.cpp Metal"`.
- `platform === "darwin"` with `hasMetal: true` (Intel Mac with Metal) → `backend: "apple-silicon-metal"`, `recommendedEngine: "mlx / llama.cpp Metal"` (with a note that MLX requires Apple Silicon).

Full hardware-neutral and M4 reference details live in `docs/specs/compute-nodes-setup.md` and `docs/specs/m4-macbook-lan-compute-setup.md`.

### 3.1 Unified-Memory Sizing Tiers

Keep ~15–20% unified memory free for macOS, WindowServer, and the desktop shell to prevent SSD swap thrash:

| Unified Memory Tier | Typical Hardware | Recommended Model Class (4-bit) | KV-Safe Context Ceiling | Recommended Concurrency |
| --- | --- | --- | --- | --- |
| **16 GB** | Base M-series MacBook / Mac mini | 7B–14B 4-bit (e.g., `Qwen3-14B` `Q4_K_M` / MLX 4-bit) | `16k–32k` | `1` slot (`--max-slots 1`) |
| **24–36 GB** | M3/M4 24–32 GB, M-series Pro 36 GB | 14B–32B 4-bit (or `Qwen4-35B-A3B` 4-bit on 32–36 GB) | `32k–64k` | `1` slot (`--max-slots 1`) |
| **48 GB (M4 Pro — Primary Target)** | **Apple M4 Pro · 48 GB** | `Qwen4-35B-A3B` (4-bit MLX / `Q4_K_M` GGUF) or `Qwen3-32B` (4-bit) | `65536–98304` | `2` slots (`--max-slots 2`) |
| **96–128 GB** | M-series Max / Ultra Workstation | `Qwen4-35B-A3B` / `Qwen3-32B` (Q4–Q6) or larger MoE/dense models | `96k–128k` | `2–4` slots (watch swap headroom) |

If `memory_pressure` drops below ~15% free or decode speed collapses to `<5 tok/s`, immediately drop `--max-slots` by 1 or halve `--ctx`.

### 3.2 Local Inference Engine Setup

| Engine | Strengths | API Compatibility | Auth / Concurrency |
| --- | --- | --- | --- |
| **`llama.cpp` (`llama-server` Metal)** | **Recommended default** for multi-slot stability and API parity | OpenAI (`/v1/chat/completions`, `/v1/models`) + Anthropic (`/v1/messages`) | Native `-np <slots>`, `-fa on`, `--api-key` |
| **`mlx-lm` (`mlx_lm.server`)** | Peak single-stream Apple Silicon Metal decode bandwidth | OpenAI (`/v1/chat/completions`, `/v1/models`) | Single-request oriented; put behind Tailscale ACLs or a bearer-auth proxy |
| **`Ollama`** | Simplest zero-config installation and model pulling | OpenAI (`/v1/chat/completions`, `/v1/models`) | `OLLAMA_NUM_PARALLEL`; protect outside loopback via Tailscale or firewall |

Quick setup reference (preview safely with `--dry-run` before binding):

```bash
# Option 1 (Recommended): llama.cpp with Metal (via Homebrew)
brew install llama.cpp
python3 scripts/compute-server.py --engine llama-cpp --dry-run

# Option 2: mlx-lm in an isolated virtualenv (Apple Silicon only)
python3 -m venv ~/.venvs/mlx-lm
source ~/.venvs/mlx-lm/bin/activate
pip install --upgrade pip mlx-lm
python3 scripts/m4-lan-server.py --engine mlx-lm --dry-run

# Option 3: Ollama fallback
brew install ollama
ollama pull qwen3:14b
python3 scripts/m4-lan-server.py --engine ollama --dry-run
```

`scripts/compute-server.py` is the canonical hardware-neutral launcher; `scripts/m4-lan-server.py` remains a thin backward-compatible wrapper.

### 3.3 LAN Compute Node Pairing (Tailscale / Private LAN / PackWire Pool)

WolfePack treats owned machines (such as an M4 Pro MacBook on the LAN) as `$0` `lan_compute` nodes in the unified compute pool alongside the primary workstation, using private-network-only transport (Tailscale `100.64.0.0/10`, RFC1918 LAN, or PackWire-compatible LAN/QUIC peer routing as the transport layer evolves) with fail-closed SSRF validation:

```bash
# 1. Auto-detect hardware, Tailscale IPv4, and local models into ~/.wolfepack/lan-node.json
howl node init

# 2. Generate and transfer the shared bearer token via OS secret store (never in git/JSON)
howl node token generate
howl node token send <tailscale-peer>
howl node token import     # on the peer machine (verifies sha256 fingerprint)

# 3. Serve with caffeinate on macOS so idle sleep does not interrupt runs
howl node serve --caffeinate

# 4. Probe health and run the matched benchmark scorecard
howl node probe
howl node bench
howl node status
```

Direct stdlib Python equivalents: `scripts/lan-node.py`, `scripts/lan-node-probe.py`, and `scripts/bench-lan-vs-5090.py`.

**Security invariants (fail-closed):**
- Bind strictly to loopback (`127.0.0.1`), RFC1918 LAN, or Tailscale CGNAT (`100.64.0.0/10`) — never expose `:8086` on public Wi-Fi or `0.0.0.0`.
- Keep the shared token strictly in macOS Keychain, Windows User env, or `$WOLFEPACK_LAN_M4_TOKEN`.
- Enable the paired node in **WolfeDen Settings → Compute Nodes** (`~/.wolfepack/remote-nodes.json`, default-off). After 2 consecutive failed probes (for example, sleeping laptop), the breaker cools down for 60 seconds and falls back gracefully.
- Sensitive workloads (`P0`, `security`, `auth`, `oauth`, `billing`, `payment`, `stripe`, `secret`, `credentials`, `cve`, `rbac`, `migration`, `tier-3`) are hard-blocked from LAN compute nodes.

### 3.4 macOS Diagnostics & Logs Path

Per `resolvePlatformLogsDir()` in `packages/desktop/src/platform.js`:
- **Preferred:** `~/Library/Logs/WolfeDen`
- **Fallback:** `~/.wolfepack/logs` (returned if it exists and `~/Library/Logs/WolfeDen` does not)

If neither directory exists yet, `resolvePlatformLogsDir()` returns `~/Library/Logs/WolfeDen` so the caller creates logs in the native macOS location.

---

## 4. Linux Desktop Feasibility & Support Matrix

### 4.1 Supported Distributions & Packaging Formats

Configured under `linux` in `packages/desktop/electron-builder.yml` (`category: Development`, `maintainer: "WolfePack <hello@wolfepack.dev>"`, `icon: build/icon.png`):

| Format | Target Distros | Architectures | Status | Update / Supervision Fit |
| --- | --- | --- | --- | --- |
| **`AppImage`** | Universal (Ubuntu 22.04/24.04 LTS, Debian 12+, Fedora, Arch) | `x64`, `arm64` | **Primary supported target** | No root required; portable single-file atomic swap update |
| **`.deb`** | Debian 12+, Ubuntu 22.04/24.04 LTS & derivatives | `x64`, `arm64` | **Secondary supported target** | Standard `apt`/`dpkg` desktop integration; optional GPG-signed repo later |
| **Flatpak** | N/A | N/A | **Not supported (evaluated)** | Sandbox conflicts with agent CLIs writing git worktrees and accessing `~/.claude` / `~/.wolfepack` (RFC §5.2) |

### 4.2 Wayland vs X11 System Tray Caveats

Electron tray icons on Linux depend on the desktop environment and display server:

| Environment | Tray Behavior | Caveats & Required Packages |
| --- | --- | --- |
| **X11 (XFCE, Cinnamon, MATE, i3, KDE)** | Standard system tray / StatusNotifierItem (SNI) | Works out of the box when `libayatana-appindicator3` (or `libappindicator3`) is installed. |
| **Wayland — KDE Plasma** | Native SNI support | Reliable tray icon rendering and click menus. |
| **Wayland — GNOME (Ubuntu default)** | No built-in legacy tray | Requires the **AppIndicator and KStatusNotifierItem Support** extension plus `libayatana-appindicator3`. |
| **No active tray (`trayActive: false`)** | `shouldKeepAliveOnAllWindowsClosed('linux')` returns `false` | Closing the main window exits the shell cleanly instead of stranding a hidden headless window (per `packages/desktop/src/platform.js`). |

Verify library presence on Debian/Ubuntu with `dpkg -l | grep -i appindicator` and pass `--ozone-platform-hint=auto` only after validating on the target compositor.

### 4.3 Linux Diagnostics & Logs Path (`XDG_STATE_HOME`)

Per `resolvePlatformLogsDir()` in `packages/desktop/src/platform.js`:
- **Preferred (when `XDG_STATE_HOME` is set):** `$XDG_STATE_HOME/wolfepack/logs`
- **Fallback:** `~/.wolfepack/logs` (returned if `$XDG_STATE_HOME` is unset, or if `~/.wolfepack/logs` already exists and the XDG path does not)

This keeps desktop logs aligned with the XDG Base Directory specification while remaining compatible with existing `~/.wolfepack/logs` installations.

### 4.4 Local Inference & Accelerator Matrix (NVIDIA CUDA vs CPU/Cloud)

Per `detectLocalInferenceHint()` in `packages/desktop/src/platform.js` and `docs/specs/compute-nodes-setup.md`:

| Probe Condition | `backend` | `recommendedEngine` | Notes |
| --- | --- | --- | --- |
| `nvidia-smi` present (`hasNvidiaSmi: true`) | `nvidia-cuda` | `basalt / vLLM CUDA` | ≥28 GB VRAM typically targets `basalt` (4 slots); smaller NVIDIA GPUs target `vllm` (2 slots). |
| No NVIDIA GPU reported (`hasNvidiaSmi: false`) | `cpu-fallback` | `cloud-or-cpu` | Recommends installing NVIDIA drivers/CUDA toolkit for GPU acceleration or running in Cloud/Subscription Mode. |

For AMD GPUs (`rocm-smi` / `vulkaninfo --summary`), `howl node init` detects VRAM/unified memory and falls back to `llama.cpp` sizing as documented in `docs/specs/compute-nodes-setup.md`.

### 4.5 Headless Daemon Option (`systemd --user`)

For Linux servers or dev boxes without a desktop GUI, run the Go supervisor (`howl den serve`) under a **per-user** `systemd --user` unit instead of the Electron shell. Never install a root/system-level service, because agent CLIs must run inside the owning user's session and credential/fence context (RFC §3.2).

Linux orphan-proofing is already implemented in `howl` via `PR_SET_PDEATHSIG(SIGKILL)` (`childjob_linux.go`). Example user unit (`~/.config/systemd/user/wolfepack-den.service`):

```ini
[Unit]
Description=WolfeDen local proxy supervisor (howl den serve)
After=network.target

[Service]
Type=simple
ExecStart=%h/.local/bin/howl den serve
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
```

Enable and inspect the headless daemon:

```bash
systemctl --user daemon-reload
systemctl --user enable --now wolfepack-den.service
systemctl --user status wolfepack-den.service
journalctl --user -u wolfepack-den.service -n 50
```

For headless servers that should stay up after SSH logout, opt into lingering explicitly as the operator: `loginctl enable-linger "$USER"`.

---

## 5. Remaining External Gates Before M2 Sign-Off

Automated hermetic tests (`tests/test_wp_kzl_3_desktop_matrix.py`, `tests/test_wp_kzl_3_docs_and_setup.py`, and `packages/desktop/test/platform.test.js`) verify packaging configuration, minimal entitlements, secret hygiene, and pure Node helpers with zero credentials. The following **external gates** remain before closing M2 (`wp-kzl.3`):

| Gate | Requirement | Owner | Unblocks |
| --- | --- | --- | --- |
| **Gate G2 (CEO Tier-3 Spend)** | Approve **Apple Developer Program** ($99/yr) and provision Developer ID Application cert + notarization credentials strictly in protected CI secrets (`APPLE_ID`, `APPLE_TEAM_ID`, `APPLE_APP_SPECIFIC_PASSWORD`, `CSC_LINK`). | CEO (`ops` bead) | Signed & notarized macOS GA distribution (also shared with M3 TestFlight / M4 App Store) |
| **Physical macOS Smoke Test** | Run the Section 2.5 checklist on physical macOS `arm64` (M4 Pro) + `x64`: `lipo -archs`, offline `.dmg`, `spctl --assess -vv`, `launchd` LaunchAgent orphan test, `~/Library/Logs/WolfeDen`, and Metal/M4 local inference probe. | Release / QA | macOS M2 acceptance |
| **Physical Linux Smoke Test** | Test `AppImage` + `.deb` on Ubuntu 24.04 (`x64` / `arm64`), verify Wayland/GNOME (`libayatana-appindicator3` + SNI extension) vs X11 tray behavior, `$XDG_STATE_HOME/wolfepack/logs`, `systemd --user` headless daemon, and `PR_SET_PDEATHSIG` orphan kill. | Release / QA | Linux M2 acceptance |
| **Gate G1 Alignment Note** | Align comment-only gate labels (`G1` vs `G2`) in `packages/desktop/electron-builder.yml` and `packages/desktop/build/entitlements.mac.plist` in a future config PR if desired (intentionally untouched in Slice 2B). | Maintainer | Doc/comment consistency |
