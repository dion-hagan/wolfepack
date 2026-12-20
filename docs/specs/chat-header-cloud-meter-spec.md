# Spec: Chat Header Cloud Usage Meter (Total − Current / Current / Remaining + Est. 100% Burn Date)

- **Requested by:** Dion (CEO), coordinated via Den Lead Sara (`#den`) -> Torin (`#wolfepack-neon`)
- **Worktree:** `C:\code\wolfepack-wt\chat-header-cloud-meter` (branch `sara/chat-header-cloud-meter`, cut from `ab0ad2b`)
- **Model budget:** Use Neon (`antigravity-pro`) Beta / `local-basalt` Pups (fall back to Claude if needed).

---

## Goal

In WolfeDen's chat header (`#hdrCost`), cloud-plan chats currently only show the **current chat's** weekly usage `%` (e.g. `2.4% weekly`). Add **Total Cloud Usage spend %** alongside it as a compact **3-segment meter** with an **estimated 100% burn date**:

1. **Other chats (`total - current`)** — distinct muted/secondary bar color
2. **Current chat (`current`)** — bright platform-accent bar color (highlighting this chat's share)
3. **Remaining (`100 - total`)** — subtle empty track fill
4. **Estimated 100% burn date** — projected local date/time when total cloud usage reaches `100%` at the current rolling burn pace.

---

## Backend Requirements (`packages/wolfeden/server.py`)

1. **Per-Platform Total Cloud Usage & Burn Projection Helper:**
   - Add a clean helper (e.g. `_compute_platform_cloud_usage(...)`) that computes for each cloud plan platform (`claude`, `antigravity`, `codex`):
     - `total_weekly_pct`: float (`0.0–100.0+`, using live OAuth `seven_day_pct` for Claude when `quota_live` is True, otherwise aggregated 7-day spend divided by the platform's weekly limit USD).
     - `resets_at`: ISO-8601 reset timestamp if known (e.g. `seven_day_resets_at` for Claude), else `None`.
     - `burn_rate_pct_per_day`: rolling daily burn velocity (preferring weighted/recent 24h pace when non-zero, falling back to 7d average pace so short idle gaps don't falsely report 0, while genuine 0 usage returns `0.0`).
     - `est_burn_100_at`: ISO-8601 UTC timestamp when `total_weekly_pct` is projected to reach `100%`:
       - If `total_weekly_pct >= 100.0`: `est_burn_100_status = "reached"` (`est_burn_100_at = now_iso`).
       - Else if `burn_rate_pct_per_day > 0`: `days_left = (100.0 - total_weekly_pct) / burn_rate_pct_per_day`; compute `est_burn_100_at = now + days_left`, `est_burn_100_status = "projected"`.
       - Else: `est_burn_100_at = None`, `est_burn_100_status = "idle"`.
     - `hits_before_reset`: `bool | None` (when both `est_burn_100_at` and `resets_at` are known, True if `est_burn_100_at < resets_at`).
2. **Expose to Frontend cleanly (zero extra polling):**
   - Attach `cloud_usage` summary on `spend_guard` (keyed by platform: `claude`, `antigravity`, `codex`) AND/OR attach `cloud_total_weekly_pct`, `cloud_other_weekly_pct`, `cloud_remaining_pct`, `cloud_burn_rate_pct_per_day`, `cloud_est_burn_100_at`, `cloud_est_burn_100_status`, `cloud_resets_at`, `cloud_hits_before_reset` directly onto cloud-plan session `stats` (where `weekly_limit_pct` is already attached around `server.py:L5996-6050`).
   - Safe segment clamping:
     - `current_pct = max(0.0, min(100.0, chat_weekly_pct))`
     - `effective_total_pct = max(current_pct, min(100.0, total_weekly_pct))` (handles minor cache/sampling skew cleanly so `other` never goes negative and segments always sum to `<= 100%`)
     - `other_pct = max(0.0, effective_total_pct - current_pct)`
     - `remaining_pct = max(0.0, 100.0 - effective_total_pct)`

---

## Frontend Requirements (`packages/wolfeden/index.html`)

1. **Chat Header 3-Segment Cloud Usage Meter (`#hdrCost` / `#hdrCloudMeter`):**
   - For `cost_mode === "plan"` chats (Claude, Antigravity/Neon, Codex), render a crisp, compact inline meter chip inside the chat header:
     - Visual pill bar (e.g. `56–72px` wide, `6–7px` tall, rounded) with **3 clearly distinct colored segments**:
       1. `.cloud-seg-other` (`total - current`): distinct muted steel/indigo-slate fill (clearly visible in both dark & light themes).
       2. `.cloud-seg-current` (`current`): bright vibrant accent fill (platform color / warm amber at ≥80% total / red at ≥95% total) with a crisp 1px separator when `other > 0 && current > 0`.
       3. `.cloud-seg-remaining` (`100 - total`): subtle track background.
     - Compact label next to the meter, e.g.:
       - `48% cloud` (with subtle `· 4.2% chat`) and **`· 100% ~Sun Dec 20`** (or `· 100% ~Today 9p` / `· 100% reached` / `· low burn` when idle).
     - **Rich hover tooltip (`title`)** showing:
       - Platform & source (`Claude weekly (live OAuth)` or `Antigravity weekly (est.)`)
       - Total used (`48.0%`) = Other chats (`43.8%`) + This chat (`4.2%`) · Remaining (`52.0%`)
       - Burn pace (`~18.5%/day`) & **Est. 100% burn date** (formatted in local timezone, plus "before reset" / "after reset" hint if `resets_at` is present).
   - Keep `$0.00 local` and `$X.XX API` chips clean and unchanged for local GPU and pay-per-token API sessions.
   - Ensure narrow/mobile header responsive rules (`@media`) keep the header tidy without wrapping or overflowing.

---

## Verification & Landing

1. Add `tests/test_chat_header_cloud_meter.py` testing:
   - Segment clamping & math (`other`, `current`, `remaining` always non-negative and sum to `100%`; handles `current > total` skew gracefully).
   - Burn-rate & `est_burn_100_at` projection (projected date, already >= 100%, zero/idle burn, `hits_before_reset` True/False).
   - Multi-platform support (`claude`, `antigravity`, `codex`) and `local` / `api` sessions unaffected.
   - `index.html` contains the 3-segment meter classes, formatting helper, and responsive CSS cleanly.
2. Run `CI_COMMAND`, `pytest tests/test_chat_header_cloud_meter.py tests/test_chat_header_tok_rate.py`, and ensure zero regressions.
3. Merge to `main`, push, and reply to `#den` with commit SHA + test counts (note if WolfeDen `:4100` restart is needed to show live in the UI).
