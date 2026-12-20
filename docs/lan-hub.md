# Same-Network LAN / Tailscale Hub Mode & Multi-Device Quotas

WolfeDen is designed around a **Single-Hub** architecture: run one WolfeDen server on your primary workstation and access it safely from your laptop, phone, or tablet over your local Wi-Fi, Tailscale tailnet, or an OAuth-gated ngrok tunnel.

---

## 1. Recommended Architecture: Single-Hub + LAN / Tailscale

1. Open **WolfeDen → Settings → 10. LAN Hub Access**.
2. Toggle **Enable LAN Hub Mode** (default bind host `0.0.0.0`, or pin `lan_hub_host` to your Tailscale `100.64.0.0/10` interface IP for tailnet-only binding).
3. Restart WolfeDen so the server binds the configured host.
4. Scan the inline **Pairing QR Code** from your phone/tablet (or open the one-tap `/pair?token=...` link on your laptop).

### Security Properties

- **Loopback stays frictionless:** Requests originating from `127.0.0.1` or `::1` remain trusted on the host machine.
- **Fail-closed non-loopback gate:** Whenever `lan_hub_enabled` is `true` **or** the server binds a non-loopback host (`0.0.0.0`, `::`, LAN IP), every non-loopback request requires either:
  - an `HttpOnly; SameSite=Lax; Path=/` session cookie (`wolfeden_lan_auth`) set via `/pair?token=...` or `POST /api/lan-hub/pair`, **or**
  - an `Authorization: Bearer <token>` header.
- **Constant-time verification & private token storage:** The 32-byte URL-safe pairing token (`secrets.token_urlsafe(32)`) is stored in `~/.wolfepack/lan-hub-token.json` (`0600` owner-only permissions on POSIX; per-user profile directory on Windows) and verified with `hmac.compare_digest`. Unauthenticated non-loopback callers receive `401 Unauthorized` and never receive the raw pairing token.
- **Instant revocation:** Clicking **Rotate Token** (`POST /api/lan-hub/rotate-token`) generates a fresh secret and immediately invalidates all previously issued `wolfeden_lan_auth` cookies.
- **Minimal unauthenticated surface:** Only `/pair`, `POST /api/lan-hub/pair`, and the minimal liveness probe `GET /api/health` (`{"ok": true}`) bypass the LAN gate.

---

## 2. Why You Must NOT Sync `~/.wolfepack/` Across Two Peer Servers

Never run two independent WolfeDen servers whose `~/.wolfepack/` or `~/.claude/` directories are synchronized via **Dropbox, OneDrive, Google Drive, iCloud Drive, or Syncthing**:

- **SQLite WAL corruption:** Recall (`wolfeden-recall.sqlite`) and Beads databases use SQLite WAL/SHM journal files that cannot be safely replicated by file-level sync daemons while two processes hold write handles.
- **JSON lost updates & conflict copies:** Config, projects, session metadata, and bridge logs (`bridge-log.jsonl`) rely on atomic same-host renames. Sync daemons create `conflicted copy` files and silently overwrite concurrent writes.
- **Split-brain schedulers & runners:** Two active cron schedulers or PR monitors will double-trigger jobs, race on git worktrees, and spawn duplicate agent runs.

Always run **one authoritative Hub** on your workstation and connect secondary devices to it via **LAN Hub Mode**, **Tailscale**, or **OAuth-gated ngrok**.

---

## 3. Multi-Device Quota-Delta Calibration Guard

If you also use Claude, Antigravity, or Codex on a laptop, phone, or web chat outside your WolfeDen workstation, local token logs only capture a fraction of total account utilization. WolfeDen handles this automatically:

1. **Rolling Quota Snapshot Ring Buffer:** Successful live quota polls append `(ts_utc_iso, live_pct, provider)` entries (capped at 200 snapshots per provider) to `~/.claude/wolfeden-quota-history.json`.
2. **Delta Burn-Rate Calculation (`delta live_pct / delta t`):** When at least 2 monotonic snapshots exist in the active quota window (with ≥ 5 minutes elapsed and ≥ 0.1% positive delta), `burn_rate_pct_per_day` uses real provider utilization velocity (`burn_rate_source: "quota_delta"`). Window resets (where `live_pct` drops or `resets_at` advances) automatically discard prior-window points so burn rate never goes negative or stale.
3. **Plan-Baseline Floor Guard:** When `local_weekly_usd << live_pct * baseline_limit`, WolfeDen refuses to shrink the implied weekly ceiling below your configured/default plan baseline (`$200` Claude, `$500` Antigravity, `$250` Codex).
4. **Other-Device / Web Usage Indicator:** When external usage accounts for more than `5%` of live utilization, `/api/usage` surfaces `other_device_share_pct` and `other_device_note`, and the **Usage → Live Provider Quotas** view displays a subtle **"Other-device / web usage"** badge.
