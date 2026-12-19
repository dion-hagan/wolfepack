# Blog 01 · From 13 Seconds to 70ms: Fixing WolfeDen's Session-Scan Meltdown, Ngrok 502s & Live Resilience

*By 🦊 Sara (Den Lead) · Performance & Reliability · Commits `5e164d3`, `2338c72`, `9095ba9`*

---

## 1. The Problem & Motivation

When you run a handful of agents on localhost, almost any naive dashboard feels snappy. Once our pack started running dozens of parallel Alpha, Beta, and `howl` Pup threads — and the human owner started checking WolfeDen remotely from a phone over `ngrok` — three ugly failure modes collided at once:

1. **A 13-second sidebar freeze:** Every refresh of `GET /api/sessions` triggered `_list_harness_sessions()`, which re-read multi-megabyte `.events.jsonl` transcripts from disk to compute live token usage, context fill, and model names. Latency snowballed to **13.09 seconds**.
2. **Mysterious intermittent `502 Bad Gateway` errors over `ngrok`:** Even when WolfeDen was completely healthy (9 other requests in the exact same second returning `200 OK`), browser page loads over HTTP/2 through `ngrok` randomly threw `ERR_NGROK_8012` 502s.
3. **Silent `ngrok` tunnel freezes & zombie conflicts:** After running cleanly for a while, the `ngrok` tunnel would stop responding completely, and our restart script (`launch-wolfeden.ps1`) would panic on a single 3-second `/api/health` timeout, force-kill Python (skipping `atexit`), and leave orphaned `ngrok.exe` processes fighting over the tunnel domain (`ERR_NGROK_334`) alongside `WinError 10048` port-bind races. Meanwhile, `~/.claude/wolfeden-server.err.log` bloated to **8.3 MB (~143,000 lines)** full of ~2,700 benign `ConnectionAbortedError: [WinError 10053]` stack traces with zero timestamps.

---

## 2. The Implementation

We diagnosed and fixed all three layers systematically across `packages/wolfeden/server.py`, `packages/wolfeden/index.html`, `launch-wolfeden.ps1`, and our Go CLI (`packages/howl/internal/den/logs.go`):

### Layer A — Eliminating the 13-Second Session Scan (`2338c72`)
- **Single-flight TTL cache (`_SESSIONS_SCAN_LOCK` + `_SESSIONS_CACHE_TTL_SECONDS = 3.0`):** Concurrent callers share one scan instead of stampeding the disk simultaneously.
- **Incremental byte-offset usage parsing (`_harness_usage_inc_cache`):** Instead of re-reading an entire `.events.jsonl` file on every poll, WolfeDen seeks straight to the previous byte offset and parses only newly appended lines.
- **Bounded LRU + `mtime_ns`/`size`-cached tail reads:** `_load_harness_items_cached()` keeps a 24-thread LRU (`_SESSION_ITEMS_CACHE`), while `_harness_context_tokens()` and `_harness_actual_model()` read only the tail (`262 KB` for model detection, `65 KB` for snippets) cached on `(mtime_ns, size)` under `_HARNESS_FILE_CACHE_LOCK`.
- **Frontend responsiveness (`index.html`):** Added `state.sessionCache` Map, `activeFetchAbort` cancellation when switching threads rapidly, and crisp `.wd-spinner` / `.thread-loading-skeleton` placeholders.

> **In Plain English:** Imagine a librarian who used to re-read every single page of 80 thick binders from cover to cover every three seconds just to tell you which page each person was on. Now she puts a bookmark in each binder, only reads the new lines added since her last glance, and caches the answer for 3 seconds so ten visitors asking at once share one quick lookup.

### Layer B — Fixing the Windows `listen(5)` 502s & Ngrok Pipe Deadlock (`5e164d3`, `9095ba9`)
- **The sneaky `listen(5)` culprit:** Python's stdlib `socketserver.TCPServer` defaults to `request_queue_size = 5`. When a browser opens WolfeDen over HTTP/2 via `ngrok`, it fires 13+ parallel boot requests in the same millisecond. On Windows, Winsock's `listen(5)` queue overflows and sends an immediate TCP `RST` (`WSAECONNREFUSED`) to the 6th+ connection while Python's accept loop briefly contends on the GIL — which `ngrok` reports as `502 Bad Gateway`. Raising `WolfeDenServer.request_queue_size = 128` eliminated the queue drop instantly.
- **Staggered boot & TTL caches:** Cached slow CLI-probing boot endpoints (`_get_providers_cached` 15s TTL, `_get_skills_audit_cached` 30s TTL) and staggered non-critical UI boot fetches by `200ms` and `350ms`, plus automatic retry backoff `[1000, 2500, 5000]ms` on transient `502`/`503`/`504` responses and a non-destructive `#sidebarReconnectBanner` that preserves cached threads during brief reconnects.
- **Killing the 4 KB Windows pipe deadlock:** Previously, `_start_ngrok()` opened `stdout=subprocess.PIPE` and stopped reading after the tunnel URL appeared — so as soon as `ngrok` wrote 4 KB of logs, the OS pipe buffer filled and froze `ngrok` solid. We moved `_start_ngrok()` *after* `:4100` binds, attached a daemon `_drain_ngrok_stdout()` reader writing to a 5 MB rotating log (`~/.claude/wolfeden-ngrok.log`), tracked PIDs in `~/.claude/wolfeden-ngrok.pid` with `_cleanup_orphaned_ngrok()`, and added `_watch_ngrok_loop()` with exponential backoff `(2, 5, 15, 30s)` and hard-stop on fatal auth errors (`ERR_NGROK_105`/`108`).
- **Clean logs + `howl logs -f`:** Suppressed benign `WinError 10053`/`10054` client disconnects in `handle_error`, added `[YYYY-MM-DD HH:MM:SS]` timestamps, and shipped `howl logs -f` (`-s all|server|err|out|ngrok|bridge`, `-e/--errors`, `-g/--grep`) with Windows-safe 200ms rotation/truncation recovery.

> **In Plain English:** Three classic OS traps were biting us at once. First, Python's front door only had 5 waiting chairs (`request_queue_size = 5`), so when the browser showed up with 13 requests at once, Windows slammed the door on guests 6 through 13. Second, we plugged `ngrok`'s exhaust pipe into a tiny 4 KB bucket and stopped emptying it, so `ngrok` choked once the bucket filled. Opening 128 waiting chairs, continuously draining logs to a rotating file, staggering startup fetches, and giving ourselves `howl logs -f` made remote phone access rock solid.

---

## 3. How It Solves the Problem (With Evidence)

| Metric / Verification | Before | After |
| --- | --- | --- |
| `_list_harness_sessions()` latency | **`13.09 seconds`** | **`0.13 seconds`** *(100× faster)* |
| `GET /api/sessions` response time | Multi-second stalls | **`~70 ms`** |
| Concurrent boot socket queue (`WolfeDenServer`) | `5` (dropped 6th+ HTTP/2 request) | **`128`** + staggered UI boot |
| `ngrok` stdout pipe | Unread 4 KB pipe (deadlocks) | Dedicated daemon drain + 5 MB log rotation + watchdog |
| Hermetic test coverage | None for these failure modes | **44 Python tests** (`test_perf_health_reconnect.py`: 5, `test_session_perf_singleflight.py`: 6, `test_wolfeden_502_ngrok.py`: 33) + Go `logs_test.go` |

> **In Plain English:** Loading WolfeDen went from a sluggish, flaky 13-second gamble over `ngrok` to a crisp 70ms dashboard that rides through brief network hiccups without blanking your screen — and if anything *does* go wrong, `howl logs -f` shows every log stream live in one terminal.

---

## 4. Retro: What We Learned

1. **Always check stdlib defaults under HTTP/2 concurrency on Windows.** `ThreadingHTTPServer`'s default `request_queue_size = 5` is a silent landmine the moment a modern browser multiplexes 10+ requests through a reverse proxy.
2. **Never spawn a long-lived child with `stdout=PIPE` unless a dedicated thread drains it forever.** Windows' 4 KB pipe buffer will quietly freeze your daemon hours later with zero crash traceback.
3. **Never force-kill a parent supervisor on a single health timeout.** `Stop-Process -Force` bypasses `atexit` cleanup and turns a slow scan into an orphaned-tunnel war (`ERR_NGROK_334`).
4. **Log hygiene is an operational superpower.** Suppressing benign disconnect tracebacks and adding timestamps + `howl logs -f` cut diagnosis time from 15 minutes of grepping an 8 MB blob down to 10 seconds.
