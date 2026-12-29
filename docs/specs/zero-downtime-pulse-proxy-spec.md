# Spec: Zero-Downtime Pulse Restarts — `howl` `:4100` Proxy + `--standby` Backend & Promote Handoff (`wp-4y0.16`)

> **Author:** 🐺 Iri (Alpha, design spike with Dion) · **Date:** 2026-12-21  
> **Bead:** `wp-4y0.16` (Parent Initiative: `wp-4y0` — *Server Operations, Janitor & LAN Hub Reliability*)  
> **Target Implementer:** WolfePack — Neon (`@torin`)  
> **Status:** Finalized Option A Design Spec (ready for review & implementation)

---

## 1. Problem Statement & Design Goal

Today, every Pulse release-window checkpoint (`packages/wolfeden/pulse.py`) and manual restart (`POST /api/server/restart` in `packages/wolfeden/server.py:3880`) executes an in-place tear-down-then-rebind cycle (`_execute_server_restart`):

1. `server.py` calls `_stop_ngrok()` (killing `ngrok.exe` and tearing down `wolfepack.ngrok.io` + `:4040`), closes its `:4100` listening socket, spawns a detached replacement Python process, and calls `os._exit(0)`.
2. For **2–8 seconds** while Python imports modules, runs boot reconciliation, rebinds `:4100` (with `WSAEADDRINUSE` retries), and relaunches `ngrok`:
   - Clients on localhost, LAN, and mobile/`ngrok` see TCP connection refused, `502 Bad Gateway` (`ERR_NGROK_8012`), or `ERR_NGROK_3200`.
   - Active SSE streams (`/api/events`, `/api/sessions/<id>/stream`, `/api/tasks/<id>/stream`) drop and hit reconnect errors.
   - Detached active Pups/Betas calling `$WOLFEDEN_URL` (`http://127.0.0.1:4100`) for previews, bridge memos, or Tier-2 approvals fail mid-flight.
   - If the newly deployed Python code has a syntax error or import crash, the old server is **already dead** — leaving `:4100` down until manual intervention.

### Goal (Option A)

Eliminate Pulse/manual restart downtime and `ngrok` drops by placing a lightweight, long-lived Go reverse proxy inside `howl den` (`packages/howl/internal/den/`) on `:4100` in front of loopback-only Python `server.py` backends managed via a **strict single-writer standby-then-promote handoff**.

### Explicit Non-Goals

- **NOT active-active:** Two active `server.py` instances must **never** run side-by-side (see §2).
- **No multi-node clustering or remote HA:** Single-workstation local/LAN/ngrok hub only.
- **No live self-swap of the `howl.exe` binary:** Python/HTML/JS/skill changes hot-swap with zero downtime; upgrading `howl` itself remains an explicit `howl den stop && howl den start`.

---

## 2. Core Invariant: Single-Writer Active/Standby (Never Active-Active)

WolfeDen coordinates mutable workstation-local singletons and flat-file/SQLite stores:

| Shared Resource | Why Active-Active Breaks It |
| --- | --- |
| Cron scheduler & Safe Janitor (`scheduler.py`, `janitor.py`) | Duplicate cron/Janitor ticks & double Pup launches |
| PR Monitor, Ready-Queue Watcher, Scaling Poller (`pr_monitor.py`, `ready_queue_watcher.py`, `scaling_telemetry.py`) | Duplicate GitHub/Beads polls & duplicate Alpha wakes |
| Pulse Controller (`pulse.py`) + boot auto-resume (`run_boot_auto_resume`) | Double lock-drain triggers & duplicate post-restart Lead wakes |
| Recall FTS5 Indexer (`recall.py`, `~/.wolfepack/recall.db`) | SQLite `database is locked` write contention |
| State JSON files (`wolfeden.json`, `projects.json`, `runtime-tokens.json`, `pending-restart-resume.json`, `bridge-log.jsonl`) | Lost updates from concurrent read-modify-write |
| `ngrok` tunnel (`wolfepack.ngrok.io`, `:4040`) | `ERR_NGROK_334` static-domain conflict & tunnel tear-down |
| Council reconciliation & rotated-shift sweep (`server.py:28801-28807`) | Conflicting archive/reconcile mutations during boot |

**Invariant:** At any instant $t$, **at most one** `server.py` process is in role `active`. A replacement backend boots in `--standby` (HTTP listener bound, **zero** background loops or boot mutations), passes health/readiness verification, and promotes to `active` **only after** the old active backend has synchronously quiesced all background loops and drained in-flight non-SSE HTTP requests.

---

## 3. System Topology & Ownership Boundaries

```
  Browser / PWA / Mobile (via ngrok) / LAN / howl CLI / Agents (WOLFEDEN_URL=:4100)
                                      │
                                      ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│  howl den serve   (long-lived Go supervisor & reverse proxy)                 │
│  • Public listener:  <effective_host>:<port>  (127.0.0.1:4100 or 0.0.0.0:4100│
│                      when lan_hub_enabled=true) — NEVER unbound on reload    │
│  • Control listener: 127.0.0.1:<ctl_port>     (loopback-only ephemeral port, │
│                      Bearer <WOLFEDEN_PROXY_TOKEN>)                          │
│  • Owns:                                                                     │
│      1. Public TCP listener + HTTP/SSE ReverseProxy (FlushInterval: -1)      │
│      2. Request-holding cutover gate (queues HTTP during ~100-300ms swap)    │
│      3. `ngrok` process supervisor (tunnel stays up across Python reloads!)  │
│      4. Backend lifecycle (spawn standby, probe, quiesce, promote, rollback, │
│         crash-recovery watchdog)                                             │
│      5. Runtime state file: ~/.claude/wolfeden-proxy.json (mode 0600)        │
│      6. Proxy log: ~/.claude/wolfeden-proxy.log (10 MB rotation)             │
└──────────────────┬──────────────────────────────────────┬────────────────────┘
                   │ Active traffic + internal ctl        │ Standby probe + promote
                   ▼                                      ▼
┌─────────────────────────────────────┐  ┌─────────────────────────────────────┐
│  server.py  (Backend A: active)     │  │  server.py --standby  (Backend B)   │
│  Bound: 127.0.0.1:<port_A> (only!)  │  │  Bound: 127.0.0.1:<port_B> (only!)  │
│  • Runs Pulse, Cron, Janitor, PR    │  │  • Imports & validates config       │
│    monitor, Recall, WarmPool, etc.  │  │  • Captures boot_sha (new HEAD)     │
│  • Exports WOLFEDEN_URL=:4100 to    │  │  • ZERO background loops/mutations  │
│    every Alpha / Beta / Pup         │  │  • Serves ONLY /api/health &        │
│  • Delegates ngrok & restart to P   │  │    /_internal/{ready,promote,       │
│                                     │  │    quiesce,shutdown} (503 others)   │
└─────────────────────────────────────┘  └─────────────────────────────────────┘
```

### Key Ownership Shifts (Proxy-Managed vs. Standalone Fallback)

When `server.py` starts under the proxy, `howl` injects `WOLFEDEN_PROXY_MANAGED=1`, `WOLFEDEN_PROXY_CTL_URL`, `WOLFEDEN_PROXY_TOKEN`, `WOLFEDEN_PUBLIC_HOST`, and `WOLFEDEN_PUBLIC_PORT`.

- **When `WOLFEDEN_PROXY_MANAGED=1`:**
  1. `server.py` **always binds `127.0.0.1:<port>`** (never `0.0.0.0`), so no remote device can bypass the proxy.
  2. `_current_wolfeden_url()` (`server.py:16782`) returns `http://127.0.0.1:<WOLFEDEN_PUBLIC_PORT>` (`4100`), **not** the ephemeral backend port. Every spawned Alpha, Beta, Pup, and `howl run` talks to `:4100` and survives cutovers transparently.
  3. `server.py` **does not spawn or stop `ngrok`** directly. `howl` proxy owns `ngrok` (targeting `127.0.0.1:<public_port>`), so `wolfepack.ngrok.io` never drops during Python restarts. `PATCH /api/config` calls `POST /_ctl/ngrok/sync` and `_get_ngrok_status()` reads `GET /_ctl/ngrok/status` (cached 2s).
  4. `POST /api/server/restart` and `_trigger_pulse_server_restart` call `POST $WOLFEDEN_PROXY_CTL_URL/_ctl/reload` instead of `_execute_server_restart`.
- **When `WOLFEDEN_PROXY_MANAGED` is unset (standalone dev / `howl den start --no-proxy` / existing unit tests):**
  - `server.py` keeps 100% of its existing standalone behavior (direct bind, built-in ngrok, `_execute_server_restart`). Zero regression for existing tests.

---

## 4. Security & Isolation Invariants

### 4.1 Proxy Control Plane Isolation
- The proxy's control API (`/_ctl/*`) listens on a **separate loopback-only ephemeral port** (`127.0.0.1:<ctl_port>`), never on `:4100`.
- Every `/_ctl/*` and `/_internal/*` call requires `Authorization: Bearer <WOLFEDEN_PROXY_TOKEN>` (or `X-WolfeDen-Proxy-Token` on proxied traffic), verified with constant-time comparison (`subtle.ConstantTimeCompare` / `hmac.compare_digest`).
- `WOLFEDEN_PROXY_TOKEN` is a per-run 32-byte CSPRNG hex token generated by `howl den serve`, never placed in CLI argv, never logged, and persisted only in `~/.claude/wolfeden-proxy.json` with owner-only permissions (`0600` on POSIX, current-user ACL on Windows).
- The public `:4100` reverse proxy **rejects any client request whose path starts with `/_internal/` or `/_ctl/` with `404 Not Found`** before proxying.

### 4.2 Zero Token Leakage to Spawned Agents
`server.py:_thread_env()` (`server.py:16801`) copies `dict(os.environ)` into child agent processes. To guarantee no Alpha, Beta, Pup, WarmWorker, or BgTask can ever obtain the proxy secret:
1. In `server.py:main()`, immediately read `WOLFEDEN_PROXY_TOKEN` and `WOLFEDEN_PROXY_CTL_URL` into private module globals (`_PROXY_TOKEN`, `_PROXY_CTL_URL`, `_PROXY_MANAGED`, `_PUBLIC_HOST`, `_PUBLIC_PORT`) and **`os.environ.pop(...)` both secret/control vars** before starting any threads or child pools.
2. As defense-in-depth, `_thread_env()`, `bg_tasks.py`, and `_WarmSessionPool` also strip all `WOLFEDEN_PROXY_*` keys from child environments.

### 4.3 LAN Hub Auth Gate Preservation (`lan_hub.py`)
`lan_hub.is_request_authenticated()` (`packages/wolfeden/lan_hub.py:296`) trusts loopback callers (`127.0.0.1` / `::1`). Without explicit client-IP propagation, a remote LAN phone hitting `howl` proxy on `0.0.0.0:4100` would arrive at `server.py` from `127.0.0.1` and **bypass LAN Hub authentication**.

**Required contract:**
1. On every proxied request, `howl` proxy **unconditionally strips** any incoming client headers named `X-WolfeDen-Proxy-Token`, `X-WolfeDen-Client-IP`, `X-WolfeDen-Public-Host`, and `X-WolfeDen-Public-Port`, then sets:
   - `X-WolfeDen-Proxy-Token: <secret>`
   - `X-WolfeDen-Client-IP: <host from net.SplitHostPort(r.RemoteAddr)>` (strictly the real TCP peer IP — never derived from untrusted `X-Forwarded-For`)
   - `X-WolfeDen-Public-Host: <proxy_bound_host>`
   - `X-WolfeDen-Public-Port: <proxy_bound_port>`
   - Preserves `X-Forwarded-Proto` (from `ngrok`) so `/pair` continues setting `Secure` cookies over HTTPS.
2. In `server.py` when `_PROXY_MANAGED` is True:
   - Every non-`/_internal/*` request MUST carry a valid `X-WolfeDen-Proxy-Token` (fail closed: `403 {"ok": false, "error": "proxy_auth_required"}` if missing or invalid).
   - `_lan_hub_remote_addr()` returns `X-WolfeDen-Client-IP` (never falling back to `127.0.0.1` if header is blank).
   - `_lan_hub_bound_host()` and `_lan_hub_bound_port()` return `_PUBLIC_HOST` and `_PUBLIC_PORT`, so `GET /api/lan-hub/status` reports accurate `requires_restart`, `bind_host`, `lan_urls`, and QR pairing URLs pointing at `:4100`.
3. **Agent Bearer tokens across cutover:** `$WOLFEDEN_THREAD_TOKEN` records are already persisted atomically to `~/.wolfepack/runtime-tokens.json` (`server.py:1663`). Because Backend `B` resets its token cache during `/_internal/promote` (§6.2), every running Alpha, Beta, and Pup authenticates against `B` immediately with zero re-auth.

---

## 5. End-to-End Standby-Then-Promote Cutover Protocol

### 5.1 State Machine (`howl` Proxy)

```
  [ACTIVE(A)]
       │  POST /_ctl/reload (from Pulse, POST /api/server/restart, or `howl den restart`)
       ▼
  [SPAWNING_STANDBY(B)]  ──(spawn/ready fail or 15s timeout)──▶  Kill B, notify A
       │  B ready (GET /_internal/ready == 200)                  /_internal/reload-failed
       ▼                                                         ▶ back to [ACTIVE(A)]
  [SWITCHING]  (Hold new HTTP on cutoverCh; /api/health returns 200 w/ pid_A)
       │  1. POST A:/_internal/quiesce  (stop loops + drain in-flight HTTP, <=5s)
       │  2. POST B:/_internal/promote  (reset caches, start loops, run boot auto-resume)
       │        │
       │        ├──(promote fails)──▶ Kill B, POST A:/_internal/unquiesce,
       │        │                     release cutoverCh ▶ [ACTIVE(A)]
       │        ▼ (promote 200 OK)
       │  3. Optional LAN bind-host swap if wolfeden.json lan_hub_enabled/host changed
       │  4. Atomic swap: activeBackend = B; update wolfeden-proxy.json
       │  5. Close cutoverCh  (all held HTTP requests immediately drain to B!)
       ▼
  [ACTIVE(B)]  + async teardown of A:
               POST A:/_internal/shutdown (A closes SSE gracefully with retry: 250ms,
               exits cleanly; SIGTERM/Kill fallback after 3s)
```

### 5.2 Step-by-Step Timing & Contracts

| Step | Actor | Action & Timeout | Client Impact |
| --- | --- | --- | --- |
| **0. Pulse Drain** | Backend `A` (`pulse.py`) | Runs existing `sprint → wind_down → lock_drain` (waits for `active_count == 0` or `pulse_grace_sec`). Persists `pending-restart-resume.json`, broadcasts SSE `server_restarting` (`mode: "proxy_handoff"`), calls `POST /_ctl/reload`. | Normal operation; new spawns paused (`503 server_draining`). |
| **1. Spawn Standby** | Proxy `P` | Acquires `reloadMu` (`409 reload_in_progress` if busy). Spawns `python server.py --standby --host 127.0.0.1 --port 0 --ready-file <tmp>`. | **Zero.** `A` serves 100% of `:4100` traffic. |
| **2. Probe Standby** | Proxy `P` → `B` | Waits for `<ready-file>` atomic appearance, then polls `GET http://127.0.0.1:<port_B>/_internal/ready` every `100ms` (timeout **15s**). Verifies `role == "standby"` and `ready == true`. | **Zero.** If `B` crashes/fails, `P` kills `B` and notifies `A` (`/_internal/reload-failed`); `A` rolls back drain/Pulse cleanly. |
| **3. Enter Hold Gate** | Proxy `P` | Transitions router to `SWITCHING` with a fresh `cutoverCh` channel. New non-health HTTP requests wait on `cutoverCh` (capped at **5s**, respecting `r.Context().Done()`). `GET /api/health` immediately returns `200 {"ok":true,"proxy":true,"switching":true}` with `X-WolfeDen-Pid: <pid_A>`. | Requests wait ~100–300ms seamlessly (no 502/503!). |
| **4. Quiesce Old** | Proxy `P` → `A` | `POST http://127.0.0.1:<port_A>/_internal/quiesce` (`{"drain_timeout_s": 5.0}`). `A` sets `role = "quiescing"`, synchronously stops all background loops (§6.1), shuts down `_WARM_POOL` and non-daemon `bg_tasks` (respecting `keep_on_server_restart`), waits for `_INFLIGHT_HTTP_COUNT == 0` (excluding `/_internal/*` and SSE). | In-flight HTTP requests finish cleanly; **zero** background loops remain active on `A`. |
| **5. Promote New** | Proxy `P` → `B` | `POST http://127.0.0.1:<port_B>/_internal/promote` (timeout **30s**). `B` clears standby caches, transitions `role = "active"`, starts all background loops, hands the heavy one-shot boot scans (orphan-council reconcile, onboarding detection, archive-shift sweep) plus idempotent `run_boot_auto_resume()` to short daemon threads (wp-q00), returns `200 {"ok":true,"role":"active","pid":<pid_B>,"boot_sha":"..."}`. | **Zero cron overlap** — `B`'s loops start strictly after `A`'s stopped. |
| **6. Atomic Cutover** | Proxy `P` | Atomically sets `activeBackend = B`, persists `~/.claude/wolfeden-proxy.json`, closes `cutoverCh`. | Held HTTP requests dispatch immediately to `B` (`200 OK`). `GET /api/health` now returns `X-WolfeDen-Pid: <pid_B>`. |
| **7. Retire Old & SSE Handoff** | Proxy `P` → `A` | Async goroutine calls `POST http://127.0.0.1:<port_A>/_internal/shutdown`. `A` publishes SSE `backend_cutover` (with `retry: 250`) and closes `_SIDEBAR_SSE_HUB` + session/task SSE handlers cleanly, closes socket, exits `0`. If `A` has not exited within **3s**, `P` terminates `A`'s PID (never touching detached Pups/Betas). | Browser `EventSource` reconnects in ~250ms straight to `B` with `200 OK` (zero 502s!). |

### 5.3 Rollback Matrix

| Failure Point | Automatic Recovery | Net Downtime |
| --- | --- | --- |
| `B` fails to spawn / Python `SyntaxError` / import error / `/_internal/ready` timeout (15s) | `P` kills `B`, removes ready-file, calls `POST A:/_internal/reload-failed`. `A` calls `_restart_drain.rollback_failed_restart()`, `_PULSE_SERVICE.notify_restart_failed()`, clears `_RESTART_IN_PROGRESS` & releases `_RESTART_LOCK`. | **0 ms** (`A` never stopped serving) |
| `A:/_internal/quiesce` fails or times out (loops still stopped or hung) | If `A` confirms `loops_stopped: false`, abort before promoting `B`, kill `B`, unquiesce `A`, release `cutoverCh`. If `A` stopped loops and only a single slow request timed out after `drain_timeout_s`, proceed with `B` promotion and let `A` retire. | **0 ms** (abort) or **~5s hold** (proceed) |
| `B:/_internal/promote` returns non-200 or times out | `P` kills `B`, calls `POST A:/_internal/unquiesce` (restarts `A`'s loops, resets `role = "active"`, rolls back restart state), restores `activeBackend = A`, closes `cutoverCh`. | **~200–500 ms** hold (no dropped HTTP) |
| Double fault (`B` promote fails AND `A` unquiesce fails) | `P` terminates both and invokes the crash-recovery supervisor (§5.5) to cold-boot a fresh `server.py`. | ~2s self-heal (`:4100` & `ngrok` stay bound) |
| Active backend crashes unexpectedly outside a reload | Crash-recovery watchdog spawns a fresh `--standby` → probe → promote with backoff (`500ms → 2s → 5s → 15s`, max 5 fast crashes/60s). | ~1–2s self-heal (returns JSON `503 backend_recovering`, never TCP RST) |

### 5.4 SSE & Streaming Semantics Across Cutover

WolfeDen has three SSE endpoints (`packages/wolfeden/server.py`):
1. `GET /api/events` (`_stream_events`, line 22066) — global sidebar previews, prefs, Pulse ticks, `server_restarting`.
2. `GET /api/sessions/<id>/stream?after=<N>` (`_stream_session`, line 21969) — live thread transcript items.
3. `GET /api/tasks/<id>/stream` (`_stream_task_sse`, line 22101) — live background task chunks.

**Proxy & Backend SSE Contract:**
- **Go proxy (`httputil.ReverseProxy`):**
  - `FlushInterval: -1` (flushes every SSE chunk immediately without buffering).
  - `http.Server.WriteTimeout = 0` and `http.Transport.ResponseHeaderTimeout = 0` (prevents killing idle SSE connections).
  - `http.Transport.DisableCompression = true` (preserves `ETag`/`304` and avoids buffering compressed SSE).
- **Backend SSE streams (`server.py`):**
  - Send `retry: 250\n\n` on initial SSE handshake so browser `EventSource` reconnects in `250ms` instead of the 3s browser default.
  - On `_stream_session`, emit `id: <cursor>\n` on each `items` frame and honor the incoming `Last-Event-ID` header (falling back to `?after=`) so reconnects across a cutover resume from the exact transcript offset without replaying earlier items.
  - Because `A` closes SSE streams **only in Step 7 (after `B` is already active on `:4100`)**, every client `EventSource` reconnect lands directly on `B` with `200 OK` — **zero 502s, zero `ERR_NGROK_8012`, zero offline toast flicker**.
- **UI Restart Flow Compatibility (`packages/wolfeden/index.html:38236`):**
  - `beginRestartReconnectFlow(prevPid)` already polls `GET /api/health` and completes immediately when `X-WolfeDen-Pid` changes (`nextPid !== prev`). Under Option A, `X-WolfeDen-Pid` switches atomically from `pid_A` to `pid_B` at Step 6, so the existing UI finishes reconnect in a single poll without ever setting `sawFailure = true`.

### 5.5 Proxy HTTP Retry & Health Behavior
- **Proxy-owned `/api/health`:**
  - When `ACTIVE(X)`: proxies `GET /api/health` to `X` and adds `X-WolfeDen-Proxy-Pid: <proxy_pid>` alongside `X`'s `X-WolfeDen-Pid` and `X-WolfeDen-Started-At`.
  - When `SWITCHING`: responds directly `200 {"ok": true, "proxy": true, "switching": true}` with `X-WolfeDen-Pid: <pid_A>` (keeps `ngrok`, `howl den status`, `launch-wolfeden.ps1`, and UI polling green until `B` is active).
  - When `RECOVERING` (crash watchdog, no live backend): responds `503 {"ok": false, "proxy": true, "recovering": true}` (structured JSON, never TCP RST).
- **Idempotent race retry:** If a `GET`/`HEAD`/`OPTIONS` request encounters a transport `EOF`/dial error during a cutover transition, the proxy awaits `cutoverCh` (if switching) and retries once against the new active backend before returning JSON `503 {"ok": false, "error": "backend_unavailable"}`. Non-idempotent requests (`POST`/`PATCH`/`PUT`/`DELETE`) are **never** blindly replayed after dispatch to avoid double mutations (they are safely held *before* dispatch during `SWITCHING`).

---

## 6. Backend Specification (`packages/wolfeden/server.py`, `pulse.py`, `restart_drain.py`)

### 6.1 CLI Flags & Role Lifecycle (`server.py`)

Add two CLI arguments in `main()` (`server.py:28776`):
- `--standby` (bool, default `False`): boot in `role = "standby"` — bind HTTP socket, skip all side-effecting boot actions and background threads, wait for `/_internal/promote`.
- `--ready-file <path>` (string, default `""`): after `server = _bind_wolfeden_server(...)` succeeds, atomically write (`tmp + os.replace`) JSON:
  ```json
  {
    "port": 54322,
    "host": "127.0.0.1",
    "pid": 23456,
    "role": "standby",
    "boot_sha": "6c43bcc...",
    "started_at": "2026-12-21T10:30:01Z"
  }
  ```
  *(Supports `--port 0` so the OS allocates a collision-free ephemeral loopback port — zero TOCTOU port races.)*

Track backend role in a thread-safe state machine:
- `_BACKEND_ROLE_LOCK = threading.RLock()`
- `_BACKEND_ROLE = "active"` (when started without `--standby`) or `"standby"` (with `--standby`)
- Allowed transitions:
  - `standby → active` (via `/_internal/promote`)
  - `active → quiescing` (via `/_internal/quiesce`)
  - `quiescing → active` (via `/_internal/unquiesce`, rollback only)
  - `quiescing | standby | active → shutting_down` (via `/_internal/shutdown`)

#### Background Services Gated by Activation (`_activate_background_services()` / `_quiesce_background_services()`)

Extract the startup block currently inline in `main()` (`server.py:28800-28822`) into two clean, symmetric helpers so both normal boot, `/_internal/promote`, `/_internal/quiesce`, and `/_internal/unquiesce` share one authoritative list:

| Service / Boot Action | Started in `--standby`? | Started in `_activate_background_services()` | Stopped in `_quiesce_background_services()` |
| --- | :---: | :---: | :---: |
| `_council.reconcile_orphaned_councils()` | No | Yes (once on first activate) | N/A |
| `_thread_rotation.sweep_archive_rotated_shifts()` | No | Yes (once on first activate) | N/A |
| `_start_rotated_shift_sweep_thread()` | No | Yes | Stops via `_LOOPS_STOP_EVENT` + join |
| `_start_auto_update_thread()` | No | Yes | Stops via `_LOOPS_STOP_EVENT` + join |
| `_start_recall_indexer_thread()` | No | Yes | Stops via `_LOOPS_STOP_EVENT` + join |
| `_start_parent_wake_watcher_thread()` | No | Yes | Stops via `_LOOPS_STOP_EVENT` + join |
| `_get_cron_scheduler().start()` (incl. Safe Janitor) | No | Yes | `_CRON_SCHEDULER.stop()` |
| `_get_pr_monitor().start()` | No | Yes | `_PR_MONITOR.stop()` |
| `_pulse.run_boot_auto_resume()` + `_get_pulse_service().start()` | No | Yes (`boot_sha` already captured at boot) | `_PULSE_SERVICE.stop()` |
| `_get_scaling_poller().start()` | No | Yes | `_SCALING_POLLER.stop()` |
| `_get_ready_queue_watcher().start()` | No | Yes | `_READY_QUEUE_WATCHER.stop()` |
| `_start_ngrok()` | No | Only if **not** `_PROXY_MANAGED` | Only if **not** `_PROXY_MANAGED` |

> **Important subtle fix:** Use a dedicated `_LOOPS_STOP_EVENT` (separate from `_SHUTDOWN_EVENT`) for background loop threads so `_quiesce_background_services()` can stop all loops **without** killing active SSE connections yet, AND `/_internal/unquiesce` can cleanly clear `_LOOPS_STOP_EVENT` and restart them on rollback! `_SHUTDOWN_EVENT` is only set in `/_internal/shutdown` (after `B` is live).

### 6.2 Internal Lifecycle Endpoints (`server.py`, proxy-token authenticated only)

Every `/_internal/*` route verifies `_PROXY_MANAGED` and `hmac.compare_digest(header_token, _PROXY_TOKEN)` (else `403`).

1. **`GET /_internal/ready`**
   - Returns `200`:
     ```json
     {
       "ok": true,
       "role": "standby",
       "ready": true,
       "pid": 23456,
       "port": 54322,
       "boot_sha": "6c43bcc...",
       "started_at": "2026-12-21T10:30:01Z",
       "inflight_http": 0
     }
     ```
2. **`POST /_internal/promote`**
   - Idempotent if already `active` (`200 {"ok": true, "role": "active", "already_active": true, "pid": ...}`).
   - Rejects if `quiescing`/`shutting_down` (`409`).
   - Resets standby caches (`_reset_runtime_tokens_cache()`, sessions SWR cache, providers/skills TTL caches, `_restart_drain.reset_drain_state()`).
   - Flips `_BACKEND_ROLE = "active"`.
   - Calls `_activate_background_services()` (starts cron, Janitor, PR monitor, Pulse, scaling poller, ready-queue watcher, indexer, sweepers; the heavy one-shot boot scans — orphan-council reconcile, onboarding detection, archive-shift sweep — run on a `wolfeden-boot-init-once` daemon thread with `_LOOPS_STOP_EVENT` guards between steps, and idempotent `run_boot_auto_resume()` runs on another short daemon thread after marking `auto_resume_consumed = True` synchronously, so `/_internal/promote` returns in `<50ms`!).
   - Returns `200 {"ok": true, "role": "active", "pid": ..., "boot_sha": ...}`.
3. **`POST /_internal/quiesce`** (`{"drain_timeout_s": 5.0, "force": false}`)
   - Flips `_BACKEND_ROLE = "quiescing"` (blocks new non-internal requests with `503 {"ok": false, "error": "backend_quiescing"}`).
   - Calls `_quiesce_background_services()` synchronously (stop event, then a single join budget of `max(4.0, min(drain_timeout_s, 5.0))`s covering all background loops and managed services, wp-q00).
   - Shuts down `_WARM_POOL.shutdown_all()` and non-daemon `_BG_TASKS` (preserving detached daemons with `keep_on_server_restart`).
   - Waits up to `drain_timeout_s` for `_INFLIGHT_HTTP_COUNT == 0` (tracked via a `try/finally` counter in `WolfeDenHandler` excluding `/_internal/*` and SSE streaming loops).
   - Returns `200 {"ok": true, "quiesced": true, "loops_stopped": true, "alive_threads": [<names>], "inflight_remaining": <n>}` (`alive_threads` names any loop/service still alive at the join deadline, wp-q00).
4. **`POST /_internal/unquiesce`** (rollback path if `B` failed promote)
   - Only valid from `quiescing`. Clears `_LOOPS_STOP_EVENT`, flips `_BACKEND_ROLE = "active"`, calls `_activate_background_services(is_unquiesce=True)` (skips one-time boot auto-resume), runs `_restart_drain.rollback_failed_restart()` + `_PULSE_SERVICE.notify_restart_failed()`, clears `_RESTART_IN_PROGRESS` and releases `_RESTART_LOCK`.
   - Returns `200 {"ok": true, "role": "active", "unquiesced": true}`.
5. **`POST /_internal/reload-failed`** (rollback path if `B` failed before quiesce)
   - Runs `_restart_drain.rollback_failed_restart()`, `_PULSE_SERVICE.notify_restart_failed()`, clears `_RESTART_IN_PROGRESS`, releases `_RESTART_LOCK`.
   - Returns `200 {"ok": true, "rolled_back": true}`.
6. **`POST /_internal/shutdown`** (final teardown after `B` is live)
   - Sets `_BACKEND_ROLE = "shutting_down"` and `_SHUTDOWN_EVENT.set()`.
   - Calls `_SIDEBAR_SSE_HUB.shutdown()` (terminating SSE streams cleanly so browsers reconnect to `B`), responds `200 {"ok": true}`, then schedules `server.shutdown()` + clean process exit on a background thread (`50ms` delay so the `200` response flushes cleanly to `P`).

### 6.3 Request Gating While Not Active (`server.py`)

In `WolfeDenHandler` (`do_GET`, `do_POST`, `do_PATCH`, `do_PUT`, `do_DELETE`):
- `/_internal/*`: bypass normal role gate (enforces `_PROXY_TOKEN` auth).
- `GET /api/health`: always allowed; returns `200 {"ok": true, "role": _BACKEND_ROLE, "pid": os.getpid()}` with `X-WolfeDen-Pid`, `X-WolfeDen-Started-At`, `X-WolfeDen-Role`.
- All other routes when `_BACKEND_ROLE != "active"`: return `503 {"ok": false, "error": "backend_" + _BACKEND_ROLE}` immediately.

### 6.4 Pulse & Manual Restart Delegation (`server.py`, `pulse.py`)

In `_trigger_pulse_server_restart` (`server.py:3604`) and `_post_server_restart` (`server.py:22181`):
- Keep all existing auth, `active_run_ids` 409 check, `pending-restart-resume.json` write, `prepare_restart_rollback`, and `server_restarting` SSE broadcast identical!
- Replace `_schedule_server_restart(...)` with a thin dispatcher:
  - **If `_PROXY_MANAGED`:** spawn a daemon thread that calls `POST $_PROXY_CTL_URL/_ctl/reload` (passing `reason`, `drain_timeout_s`, `active_run_ids`, `force`, `source`). If the proxy rejects (`409` / `500` / connection error), immediately run rollback (`rollback_failed_restart`, `notify_restart_failed`, clear `_RESTART_IN_PROGRESS` & release `_RESTART_LOCK`)!
  - **Else (standalone):** run existing `_schedule_server_restart(...)` unchanged.
- `pulse.py` requires almost zero logic change — its `sprint → wind_down → lock_drain → _execute_checkpoint_restart` state machine and `notify_restart_failed()` hook already match this contract cleanly! Only verify `pulse.py` includes `"proxy_managed": bool(getattr(self._srv, "_PROXY_MANAGED", False))` in `GET /api/pulse/status` for observability.

---

## 7. `howl` Go Proxy & CLI Specification (`packages/howl/`)

### 7.1 New / Updated Go Files

| File | Responsibility |
| --- | --- |
| `packages/howl/internal/den/proxy.go` | `ProxySupervisor`: public `http.Server`, `httputil.ReverseProxy` (`FlushInterval: -1`), `SWITCHING` hold gate, loopback control server (`/_ctl/reload`, `/_ctl/status`, `/_ctl/shutdown`, `/_ctl/ngrok/sync`, `/_ctl/ngrok/status`), standby spawn/probe/quiesce/promote/rollback state machine, crash watchdog, LAN bind-host rebind, `~/.claude/wolfeden-proxy.json` atomic state persistence. |
| `packages/howl/internal/den/ngrok.go` | Proxy-owned `ngrok` lifecycle (matching `server.py:4499-4750`): OAuth guardrails (`ngrok_oauth_provider`/`ngrok_oauth_email`/`ngrok_allow_unauthenticated`), `--url=https://<domain>`, goroutine stdout drain to `~/.claude/wolfeden-ngrok.log`, `~/.claude/wolfeden-ngrok.pid` management, orphan cleanup, exponential backoff watchdog (`2s→5s→15s→30s`), permanent-error detection (`ERR_NGROK_105/108`), `SyncFromConfig()` + `Status()`. Respects `WOLFEDEN_DISABLE_NGROK`. |
| `packages/howl/internal/den/appendlog_windows.go` & `appendlog_unix.go` | True kernel-level append log opener (`FILE_APPEND_DATA | FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE` via `windows.CreateFile` on Windows; `O_APPEND` on Unix) so overlapping Backend A & B stdout/stderr writes never clobber bytes or block log rotation. |
| `packages/howl/internal/den/den.go` | Update `Start()` to launch detached `howl den serve` by default (with `--no-proxy` fallback); add `Restart()`, `LoadProxyState()`, enriched `Status` fields (`ProxyMode`, `ProxyPID`, `BackendPID`, `BackendPort`, `BootSHA`, `CutoverCount`, `LastCutoverAt`). |
| `packages/howl/internal/den/proc_windows.go` & `proc_unix.go` | Update `Stop(port)`: try graceful `POST <ctl_url>/_ctl/shutdown` first (waits up to 5s), then fall back to killing both `howl*den*serve*` and `*wolfeden*server.py*` listeners on `port` + orphan `ngrok` PID cleanup + stale `wolfeden-proxy.json` removal. |
| `packages/howl/internal/den/logs.go` | Add `proxy` log source (`~/.claude/wolfeden-proxy.log`, included in `all`) so `howl logs -f` streams cutover events alongside server and ngrok logs. |
| `packages/howl/internal/cli/den.go` | Add `howl den serve` (hidden/documented proxy daemon entry), `howl den restart` (zero-downtime reload command), `--no-proxy` flag on `howl den start`, and proxy telemetry in `howl den status`. |
| `packages/wolfeden/launch-wolfeden.ps1` | Prefer `howl den start` when `howl.exe` is installed (keeping direct `python server.py` fallback); recognize `howl*den*serve*` in wedged-process check. |

### 7.2 Proxy Control Endpoints (`127.0.0.1:<ctl_port>`, Bearer `<WOLFEDEN_PROXY_TOKEN>`)

| Endpoint | Purpose | Response |
| --- | --- | --- |
| `GET /_ctl/status` | Proxy state, active backend PID/port/`boot_sha`, switching flag, cutover count, last cutover error, ngrok status. | `200 JSON` |
| `POST /_ctl/reload` | Trigger standby-then-promote cutover (`{"reason", "source", "drain_timeout_s", "force", "sync": false}`). Returns `202` immediately (or waits for result when `sync: true`, used by `howl den restart` CLI); `409 reload_in_progress` if concurrent. | `202` / `200` / `409` |
| `POST /_ctl/shutdown` | Graceful shutdown: quiesce active backend, shut down backend, stop ngrok, close public listener, remove `wolfeden-proxy.json`, exit `0`. | `200 JSON` |
| `GET /_ctl/ngrok/status` | Current proxy-managed ngrok status dict (`state`, `url`, `detail`). | `200 JSON` |
| `POST /_ctl/ngrok/sync` | Re-read `wolfeden.json` (or accept validated config payload) and reconcile ngrok process (start/restart/stop). | `200 JSON` |

### 7.3 LAN Bind-Host Rebind During Reload
If `wolfeden.json` changes `lan_hub_enabled` or `lan_hub_host` (e.g., toggling `127.0.0.1` ↔ `0.0.0.0`), the UI shows `requires_restart = true`. On the next `POST /_ctl/reload`:
1. Proxy computes the desired bind host using the same rule as `lan_hub.effective_bind_host` (explicit CLI `--host` wins; else `lan_hub_host` when `lan_hub_enabled`, else `127.0.0.1`).
2. If desired host differs from current `listenHost`, the proxy passes the new `WOLFEDEN_PUBLIC_HOST` to standby `B`.
3. Immediately after `B` promotes (Step 5), the proxy closes its old public `net.Listener`, binds `<new_host>:<port>`, and starts `http.Server.Serve(newListener)`. If binding `<new_host>:<port>` fails, it re-binds `<old_host>:<port>` and surfaces the bind error cleanly.

### 7.4 Windows Process Hygiene
- Spawn `server.py` with `CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW` and `HideWindow: true` (reusing `detachCmd` / `procutil.HideWindow` — zero console window flashes).
- Do **not** wrap `server.py` in a Windows Job Object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`, because active Pups/Betas spawned by `server.py` must survive backend termination. Instead, terminate only the specific retired backend PID if it doesn't exit cleanly within 3s of `/_internal/shutdown`.
- Use `howl den start` / `howl den stop` cleanly across rebuilds: rebuild `packages/howl/bin/howl.exe` and install to `%LOCALAPPDATA%\wolfepack\bin\howl.exe` once tests pass.

---

## 8. Hermetic Test Plan & Acceptance Matrix

All tests MUST follow Standing Rule #7: strictly hermetic (`tests/_isolation.py` / `t.TempDir()`, ephemeral `:0` ports, `WOLFEDEN_DISABLE_NGROK=1`, `WOLFEDEN_DISABLE_PULSE=1` for passive fixtures, zero touches to live `~/.claude/`, `~/.wolfepack/`, or `:4100`).

### 8.1 Go Unit & Integration Tests (`packages/howl/internal/den/proxy_test.go`, `ngrok_test.go`)
1. **Zero-drop cutover under concurrent load:**
   - Start `ProxySupervisor` on `127.0.0.1:0` with a fake HTTP+SSE backend (fast Go test helper or mock `server.py` harness).
   - Run 20 concurrent client goroutines issuing `GET` requests every `10ms` across a `POST /_ctl/reload`.
   - Assert: **0 non-200 responses**, **0 connection resets**, `X-WolfeDen-Pid` switches from `A` to `B`, and `cutover_count == 1`.
2. **SSE continuity & immediate flush:**
   - Open an SSE stream through the proxy, verify frames arrive in `<50ms` (proving `FlushInterval: -1`).
   - Trigger cutover; verify old SSE stream closes cleanly *after* `B` is active, and immediate client reconnect hits `B` with `200 OK` (zero 502s).
3. **Rollback on bad standby (crash / syntax error / readiness timeout):**
   - Point reload at a failing backend binary/script that exits non-zero (and another that hangs without writing ready-file).
   - Assert: proxy kills failed standby, notifies `A:/_internal/reload-failed`, `A` continues serving `200 OK` with **zero dropped requests**, `active_backend_pid` stays `pid_A`.
4. **Rollback on promote failure (`unquiesce`):**
   - Standby passes `/_internal/ready` (`200`) but returns `500` on `/_internal/promote`.
   - Assert: proxy kills `B`, calls `A:/_internal/unquiesce`, held requests drain cleanly to `A`, `active_backend_pid` stays `pid_A`.
5. **Security boundary tests:**
   - Client request to `:4100/_internal/promote` or `:4100/_ctl/reload` → `404`.
   - Spoofed `X-WolfeDen-Client-IP: 127.0.0.1` and `X-WolfeDen-Proxy-Token: fake` sent by client → stripped and overwritten by proxy with real peer IP and real token.
   - `/_ctl/*` without Bearer token or with wrong token → `401`/`403`.
6. **Crash-recovery watchdog:**
   - Kill active backend PID externally; verify proxy automatically boots replacement standby, promotes it, and recovers `/api/health == 200` within 3s.

### 8.2 Python Unit & Integration Tests (`tests/test_standby_handoff.py`)
1. **`--standby` isolation (zero duplicate crons / side effects):**
   - Boot `server.py --standby --port 0 --ready-file <tmp>` inside isolated temp dirs with a synthetic cron schedule due immediately and a pending `pending-restart-resume.json`.
   - Assert: `--ready-file` is written with valid `port`/`pid`/`boot_sha`; `GET /api/health` returns `200` with `role == "standby"`; normal API routes (e.g. `GET /api/sessions`, `POST /api/runs/launch`) return `503 backend_standby`; **0 cron executions**, **0 auto-resume wakes**, **0 ngrok launches**.
2. **Promote + Quiesce + Unquiesce lifecycle:**
   - Call `POST /_internal/promote` with valid token → verify `role == "active"`, cron/Pulse start, `run_boot_auto_resume()` fires **exactly once** (`auto_resume_consumed == True`), and `runtime-tokens.json` written *after* standby boot is immediately recognized on first authenticated agent request.
   - Call `POST /_internal/quiesce` while one mock request is in flight → verify background loops stop synchronously, in-flight request completes, new non-internal request gets `503 backend_quiescing`.
   - Call `POST /_internal/unquiesce` → verify loops restart, rollback clears `_RESTART_IN_PROGRESS`, and normal routes return `200`.
3. **Zero overlap end-to-end (real `howl` proxy + two real `server.py` processes):**
   - Boot `ProxySupervisor` with real `server.py` (using a 1-second test cron counter writing timestamped ticks + PID to a temp log).
   - Trigger `POST /api/pulse/trigger` (or `POST /api/server/restart`).
   - Verify:
     - `last_tick_ts(pid_A) < first_tick_ts(pid_B)` (**strictly zero overlap / zero duplicate cron ticks**).
     - Detached mock Pup process holding `$WOLFEDEN_THREAD_TOKEN` and calling `$WOLFEDEN_URL/api/preview` continuously across cutover gets **100% `200 OK`** (and `$WOLFEDEN_URL` points to the proxy port, NOT the ephemeral backend port).
     - `_thread_env()` contains **no** `WOLFEDEN_PROXY_TOKEN` or `WOLFEDEN_PROXY_CTL_URL`.
4. **LAN Hub auth gate through proxy:**
   - Enable `lan_hub_enabled=true` in isolated config; send a proxied request carrying `X-WolfeDen-Proxy-Token: <valid>` and `X-WolfeDen-Client-IP: 192.168.1.42` without LAN cookie/bearer → assert `401 lan_auth_required` (proving loopback proxy connection does **not** bypass LAN Hub auth).
   - Repeat with valid LAN Bearer/cookie → assert `200 OK`.

---

## 9. Phased Implementation Order (Recommended for `@torin`)

1. **Slice 1 — Python `--standby` & `/_internal/*` Lifecycle (`server.py`, `pulse.py`, `tests/test_standby_handoff.py`):**
   - Extract `_activate_background_services` / `_quiesce_background_services`, add `--standby`, `--ready-file`, `_LOOPS_STOP_EVENT`, `_INFLIGHT_HTTP_COUNT`, `/_internal/{ready,promote,quiesce,unquiesce,reload-failed,shutdown}`, proxy header auth + LAN IP forwarding, `_thread_env` secret stripping, SSE `retry: 250` + `Last-Event-ID`, and proxy-delegated restart/ngrok hooks.
   - Independently testable with Python unit tests before Go proxy lands.
2. **Slice 2 — Go `howl` Proxy + Proxy-Owned `ngrok` (`packages/howl/internal/den/proxy.go`, `ngrok.go`, `appendlog_*.go`, `den.go`, `proc_*.go`, `logs.go`, `cli/den.go`):**
   - Implement `ProxySupervisor`, control plane, request-holding cutover gate, standby-then-promote orchestrator, rollback & crash watchdog, proxy-owned `ngrok` supervisor, `howl den serve|restart|start|stop|status`, `howl logs -s proxy`, and `launch-wolfeden.ps1` update.
   - Full Go test suite + end-to-end real-`server.py` hermetic cutover test.
3. **Slice 3 — Docs & Binary Rollout:**
   - Update `/guide` + `docs/glossary.md` + `docs/faq.md` (Standing Rule #10: document proxy mode, `howl den restart`, `howl logs -s proxy`, and `--no-proxy` fallback).
   - Rebuild & install `howl.exe`, run full repo CI + `glm-pro` P1 Reviewer audit before merging to `main`.
