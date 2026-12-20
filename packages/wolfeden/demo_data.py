"""100% synthetic, public-safe demo fixtures for WolfeDen `--demo-data` screenshots & previews."""

from __future__ import annotations

import datetime
import statistics

DEMO_ALPHAS = [
    {
        "handle": "wolfe",
        "name": "Wolfe",
        "gender": "male",
        "traits": ["decisive", "careful", "security-first"],
        "model": "claude-opus",
        "pack_id": "claude",
        "color": "#e89c52",
        "builtin": True,
    },
    {
        "handle": "neon",
        "name": "Neon",
        "gender": "neutral",
        "traits": ["strategic", "fast", "cross-system"],
        "model": "antigravity-pro",
        "pack_id": "neon",
        "color": "#5bc0eb",
        "builtin": True,
    },
    {
        "handle": "codex",
        "name": "Codex",
        "gender": "neutral",
        "traits": ["pragmatic", "test-driven", "concise"],
        "model": "codex-gpt",
        "pack_id": "codex",
        "color": "#6bc48c",
        "builtin": True,
    },
    {
        "handle": "koda",
        "name": "Koda",
        "gender": "female",
        "traits": ["observability", "methodical", "docs-first"],
        "model": "OpenRouter/deepseek/deepseek-v4-pro",
        "pack_id": "hybrid",
        "color": "#b494ef",
        "builtin": False,
    },
]

DEMO_SESSIONS = [
    {
        "id": "claude:demo-wolfe-main",
        "source": "claude",
        "session_id": "9f10b2c4-1111-4000-8000-000000000001",
        "parent_id": None,
        "parent_session_id": None,
        "role": "alpha",
        "label": "Wolfe (Alpha · acme-api)",
        "display_title": "Wolfe (Alpha · acme-api)",
        "model": "claude-opus",
        "resolved_model": "claude-opus-5.5",
        "pack_id": "claude",
        "provider_id": "claude",
        "effort": "high",
        "cwd": "~/projects/acme-api",
        "git_branch": "feat/rate-limiter",
        "pr": {"number": 412, "title": "Add token-bucket rate limiter & Redis fallback", "state": "OPEN", "url": "https://github.com/dion-hagan/wolfepack"},
        "status": "running",
        "is_warm": True,
        "warm_turns": 6,
        "can_reply": True,
        "can_stop": True,
        "uses_claude_credits": False,
        "started_at": "2026-12-17T18:10:00Z",
        "updated_at": "2026-12-17T22:50:00Z",
        "status_preview": "Action needed: confirm Redis failover TTL (60s vs 300s) before merging PR #412.",
        "status_preview_kind": "action",
        "status_preview_updated_at": "2026-12-17T22:50:00Z",
        "stats": {
            "total_tokens": 148200,
            "context_used_tokens": 86400,
            "context_window_tokens": 200000,
            "context_pct": 43.2,
            "cache_hit_pct": 88.4,
            "est_cost_usd": 1.92,
            "is_local": False,
            "is_subscription": True,
        },
        "usage": {"num_turns": 6},
    },
    {
        "id": "claude:demo-beta-api",
        "source": "claude",
        "session_id": "9f10b2c4-2222-4000-8000-000000000002",
        "parent_id": "claude:demo-wolfe-main",
        "parent_session_id": "9f10b2c4-1111-4000-8000-000000000001",
        "role": "beta",
        "label": "Theo · Core API",
        "display_title": "Theo · Core API",
        "model": "claude-sonnet",
        "resolved_model": "claude-sonnet-5.5",
        "pack_id": "claude",
        "provider_id": "claude",
        "effort": "medium",
        "cwd": "~/projects/acme-api",
        "git_branch": "feat/rate-limiter",
        "status": "idle",
        "can_reply": True,
        "can_stop": False,
        "started_at": "2026-12-17T19:00:00Z",
        "updated_at": "2026-12-17T22:42:00Z",
        "status_preview": "Working: wiring burst-limit middleware tests across auth and upload endpoints.",
        "status_preview_kind": "working",
        "status_preview_updated_at": "2026-12-17T22:42:00Z",
        "stats": {
            "total_tokens": 92400,
            "context_used_tokens": 41000,
            "context_window_tokens": 200000,
            "context_pct": 20.5,
            "cache_hit_pct": 84.0,
            "est_cost_usd": 0.74,
            "is_local": False,
            "is_subscription": True,
        },
        "usage": {"num_turns": 4},
    },
    {
        "id": "harness:demo-pup-tests",
        "source": "harness",
        "run_id": "demo-pup-tests",
        "session_id": "demo-pup-tests",
        "parent_id": "claude:demo-beta-api",
        "parent_session_id": "9f10b2c4-2222-4000-8000-000000000002",
        "role": "pup",
        "label": "Add bucket unit tests",
        "display_title": "Add bucket unit tests",
        "model": "deepseek",
        "resolved_model": "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
        "pack_id": "claude",
        "provider_id": "openrouter",
        "cwd": "~/projects/acme-api",
        "status": "completed",
        "can_reply": True,
        "can_stop": False,
        "started_at": "2026-12-17T21:15:00Z",
        "updated_at": "2026-12-17T22:30:00Z",
        "status_preview": "Done: added 18 token-bucket unit tests (18/18 passing) in tests/test_limiter.py.",
        "status_preview_kind": "done",
        "status_preview_updated_at": "2026-12-17T22:30:00Z",
        "duration_s": 42,
        "stats": {
            "total_tokens": 114000,
            "context_used_tokens": 38000,
            "context_window_tokens": 1000000,
            "context_pct": 3.8,
            "cache_hit_pct": 79.5,
            "est_cost_usd": 0.04,
            "is_local": False,
            "is_subscription": False,
        },
    },
    {
        "id": "harness:demo-pup-review",
        "source": "harness",
        "run_id": "demo-pup-review",
        "session_id": "demo-pup-review",
        "parent_id": "claude:demo-wolfe-main",
        "parent_session_id": "9f10b2c4-1111-4000-8000-000000000001",
        "role": "reviewer",
        "label": "Diff & scope check #412",
        "display_title": "Diff & scope check #412",
        "model": "glm-pro",
        "resolved_model": "OpenRouter/z-ai/glm-5.4",
        "pack_id": "claude",
        "provider_id": "openrouter",
        "cwd": "~/projects/acme-api",
        "status": "completed",
        "can_reply": True,
        "can_stop": False,
        "started_at": "2026-12-17T22:10:00Z",
        "updated_at": "2026-12-17T22:38:00Z",
        "status_preview": "Done: diff review clean — zero security findings, 1 minor naming suggestion posted.",
        "status_preview_kind": "done",
        "status_preview_updated_at": "2026-12-17T22:38:00Z",
        "duration_s": 29,
        "stats": {
            "total_tokens": 64200,
            "context_used_tokens": 28400,
            "context_window_tokens": 200000,
            "context_pct": 14.2,
            "cache_hit_pct": 81.2,
            "est_cost_usd": 0.14,
            "is_local": False,
            "is_subscription": False,
        },
    },
    {
        "id": "harness:demo-neon-alpha",
        "source": "harness",
        "run_id": "demo-neon-alpha",
        "session_id": "demo-neon-alpha",
        "parent_id": None,
        "role": "alpha",
        "label": "Neon (Alpha · web-app)",
        "display_title": "Neon (Alpha · web-app)",
        "model": "antigravity-pro",
        "resolved_model": "OpenRouter/google/gemini-3.1-pro-preview",
        "pack_id": "neon",
        "provider_id": "antigravity",
        "cwd": "~/projects/acme-web",
        "status": "idle",
        "can_reply": True,
        "can_stop": False,
        "started_at": "2026-12-17T20:05:00Z",
        "updated_at": "2026-12-17T22:25:00Z",
        "status_preview": "Blocked: waiting on staging OAuth callback URL to finish mobile sign-in QA.",
        "status_preview_kind": "blocked",
        "status_preview_updated_at": "2026-12-17T22:25:00Z",
        "stats": {
            "total_tokens": 81500,
            "context_used_tokens": 48900,
            "context_window_tokens": 1000000,
            "context_pct": 4.9,
            "cache_hit_pct": 86.0,
            "est_cost_usd": 0.21,
            "is_local": False,
            "is_subscription": False,
        },
    },
    {
        "id": "harness:demo-scout-local",
        "source": "harness",
        "run_id": "demo-scout-local",
        "session_id": "demo-scout-local",
        "parent_id": "claude:demo-wolfe-main",
        "role": "pup",
        "label": "Local Qwen test sweep",
        "display_title": "Local Qwen test sweep",
        "model": "local-vllm",
        "resolved_model": "vLLM/qwen4-35b-a3b",
        "pack_id": "claude",
        "provider_id": "local-vllm",
        "cwd": "~/projects/acme-api",
        "status": "completed",
        "can_reply": True,
        "can_stop": False,
        "started_at": "2026-12-17T22:00:00Z",
        "updated_at": "2026-12-17T22:18:00Z",
        "status_preview": "Done: local Qwen4 regression sweep passed (0 failures in 18s).",
        "status_preview_kind": "done",
        "status_preview_updated_at": "2026-12-17T22:18:00Z",
        "duration_s": 18,
        "stats": {
            "total_tokens": 54000,
            "context_used_tokens": 19500,
            "context_window_tokens": 65536,
            "context_pct": 29.8,
            "cache_hit_pct": 91.0,
            "est_cost_usd": 0.0,
            "is_local": True,
            "is_subscription": False,
        },
    },
]

DEMO_THREAD_ITEMS = [
    {
        "kind": "user",
        "timestamp": "2026-12-17T22:20:00Z",
        "text": "Let's ship the Redis token-bucket rate limiter cleanly without starving health checks, and split tests out to a fast DeepSeek Pup.",
    },
    {
        "kind": "assistant",
        "timestamp": "2026-12-17T22:21:10Z",
        "text": "Split into three focused steps:\n1. **Limiter core (`limiter.py`)**: atomic Lua sliding-bucket check with local in-memory circuit-breaker fallback.\n2. **Middleware exemption**: bypass `/healthz` and `/readyz` before acquiring bucket tokens.\n3. **Delegation**: I sent `@theo` the API patch and dispatched a `deepseek` Pup for parameterized Redis outage tests.",
    },
    {
        "kind": "tool_use",
        "id": "tu-1",
        "name": "Bash",
        "input": {"command": "pytest tests/test_limiter.py -q"},
        "timestamp": "2026-12-17T22:23:00Z",
    },
    {
        "kind": "tool_result",
        "tool_use_id": "tu-1",
        "text": "18 passed in 0.64s",
        "is_error": False,
        "timestamp": "2026-12-17T22:23:05Z",
    },
    {
        "kind": "user",
        "timestamp": "2026-12-17T22:45:00Z",
        "text": "@neon compare our Redis circuit-breaker defaults against the frontend retry backoff so clients don't thundering-herd.",
    },
    {
        "kind": "assistant",
        "timestamp": "2026-12-17T22:49:00Z",
        "text": "Great call — I opened an Alpha-to-Alpha **Council** with `@neon` to align server `Retry-After` jitter with the client exponential backoff schedule. Context sits at **43.2%**, warm prompt cache is at **88.4%**, and GLM-5.4's diff review came back clean (`0` must-fixes).",
    },
]

DEMO_COUNCILS = [
    {
        "id": "cn_demo_001",
        "topic": "Align server Retry-After jitter with frontend exponential backoff on 429 responses",
        "cwd": "~/projects/acme-api",
        "participants": [DEMO_ALPHAS[0], DEMO_ALPHAS[1]],
        "max_rounds": 2,
        "status": "done",
        "created_at": "2026-12-17T22:45:00Z",
        "updated_at": "2026-12-17T22:48:30Z",
        "finished_at": "2026-12-17T22:48:30Z",
        "turns": [
            {
                "id": "tr_1",
                "round": 0,
                "speaker_type": "user",
                "speaker": "You",
                "text": "Align server Retry-After jitter with frontend exponential backoff on 429 responses so mobile clients don't thundering-herd.",
                "timestamp": "2026-12-17T22:45:00Z",
            },
            {
                "id": "tr_2",
                "round": 1,
                "speaker_type": "alpha",
                "speaker": "Wolfe",
                "handle": "wolfe",
                "model": "claude-opus",
                "text": "On the backend, emitting `Retry-After` as `ceil(base_delay * (0.75 + rand(0.5)))` keeps burst recovery smooth without leaking exact bucket internals. Keep `X-RateLimit-Reset` coarse to whole seconds.",
                "timestamp": "2026-12-17T22:46:00Z",
            },
            {
                "id": "tr_3",
                "round": 1,
                "speaker_type": "alpha",
                "speaker": "Neon",
                "handle": "neon",
                "model": "antigravity-pro",
                "text": "Agreed on coarse seconds. In the web client, if `Retry-After` is present we should honor `max(retryAfterMs, clientBackoffMs)` rather than stacking a second jitter multiplier on top — prevents double-waiting while keeping UI spinners honest.",
                "timestamp": "2026-12-17T22:47:15Z",
            },
            {
                "id": "tr_4",
                "round": 2,
                "speaker_type": "alpha",
                "speaker": "Wolfe",
                "handle": "wolfe",
                "model": "claude-opus",
                "text": "Locked in: server emits jittered integer `Retry-After`; frontend respects it verbatim up to a 30s ceiling. Assigning contract test Pup on `deepseek`.",
                "timestamp": "2026-12-17T22:48:30Z",
            },
        ],
        "summary": "Server emits jittered integer Retry-After; web client honors it verbatim up to 30s.",
    }
]

DEMO_TASKS = [
    {"id": "tsk-1", "title": "Add token-bucket Redis fallback", "status": "ready", "priority": "high", "owner": "Wolfe", "pr_url": "https://github.com/dion-hagan/wolfepack", "updated_at": "2026-12-17T22:40:00Z"},
    {"id": "tsk-2", "title": "Align 429 Retry-After backoff in web client", "status": "in_progress", "priority": "high", "owner": "Neon", "updated_at": "2026-12-17T22:48:00Z"},
    {"id": "tsk-3", "title": "Benchmark local Qwen4 64k context sweep", "status": "queued", "priority": "medium", "owner": "Koda", "updated_at": "2026-12-17T21:30:00Z"},
    {"id": "tsk-4", "title": "Verify webhook HMAC rotation", "status": "done", "priority": "low", "owner": "Theo", "updated_at": "2026-12-17T20:10:00Z"},
]


def build_demo_provider_quotas() -> dict:
    """Synthetic live-shaped provider quota payloads for demo mode."""
    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    reset_5h = (now + datetime.timedelta(hours=3, minutes=42)).isoformat(timespec="seconds").replace("+00:00", "Z")
    reset_7d = (now + datetime.timedelta(days=4, hours=6)).isoformat(timespec="seconds").replace("+00:00", "Z")
    return {
        "claude": {
            "provider": "claude",
            "source": "claude_oauth",
            "source_label": "Claude Code Live (OAuth)",
            "live_available": True,
            "is_stale": False,
            "five_hour_pct": 18.0,
            "five_hour_resets_at": reset_5h,
            "seven_day_pct": 24.0,
            "seven_day_resets_at": reset_7d,
            "extra_usage_usd": 0.0,
            "plan_type": "max",
            "rate_limit_tier": "default_claude_max_20x",
            "fetched_at": now_iso,
            "updated_at": now_iso,
            "oauth_expired": False,
            "error": None,
            "hint": "",
        },
        "antigravity": {
            "provider": "antigravity",
            "source": "agy_cli",
            "source_label": "Antigravity Live (agy CLI)",
            "live_available": True,
            "is_stale": False,
            "five_hour_pct": 6.5,
            "five_hour_remaining_pct": 93.5,
            "five_hour_resets_at": reset_5h,
            "seven_day_pct": 22.0,
            "seven_day_remaining_pct": 78.0,
            "seven_day_resets_at": reset_7d,
            "groups": [
                {
                    "name": "Gemini Models",
                    "description": "Gemini Pro and Flash models",
                    "buckets": [
                        {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "used_pct": 22.0, "remaining_pct": 78.0, "reset_time": reset_7d, "description": ""},
                        {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h", "used_pct": 6.5, "remaining_pct": 93.5, "reset_time": reset_5h, "description": ""},
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "description": "Third-party models",
                    "buckets": [
                        {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "used_pct": 0.0, "remaining_pct": 100.0, "reset_time": None, "description": ""},
                        {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h", "used_pct": 0.0, "remaining_pct": 100.0, "reset_time": None, "description": ""},
                    ],
                },
            ],
            "plan_type": "",
            "credits": None,
            "fetched_at": now_iso,
            "updated_at": now_iso,
            "auth_expired": False,
            "error": None,
            "hint": "",
        },
        "codex": {
            "provider": "codex",
            "source": "codex_oauth",
            "source_label": "Codex Live (OAuth)",
            "live_available": True,
            "is_stale": False,
            "five_hour_pct": 12.0,
            "five_hour_resets_at": reset_5h,
            "seven_day_pct": 19.5,
            "seven_day_resets_at": reset_7d,
            "primary_window": {"used_pct": 12.0, "remaining_pct": 88.0, "window_seconds": 18000, "window_label": "5h", "resets_at": reset_5h},
            "secondary_window": {"used_pct": 19.5, "remaining_pct": 80.5, "window_seconds": 604800, "window_label": "7d", "resets_at": reset_7d},
            "limit_reached": False,
            "allowed": True,
            "plan_type": "plus",
            "credits": {"has_credits": False, "unlimited": False, "overage_limit_reached": False, "balance": None},
            "fetched_at": now_iso,
            "updated_at": now_iso,
            "oauth_expired": False,
            "error": None,
            "hint": "",
        },
    }


def build_demo_spend_guard() -> dict:
    """Synthetic priority-pack-aware spend-guard payload for demo mode (wp-7q0.1).

    Mirrors the live /api/spend-guard shape: a healthy primary pack (Wolfe · Claude)
    with two healthy capped failover packs (Neon · Antigravity, Codex · GPT), so demo
    screenshots and previews never trip a Low-Spend or failover banner.
    """
    quotas = build_demo_provider_quotas()

    def _chain_entry(pack_id, pack_name, platform, platform_label, priority, is_active, alpha_model, fh_pct, sd_pct, peak_pct):
        q = quotas.get(platform, {})
        return {
            "pack_id": pack_id,
            "pack_name": pack_name,
            "platform": platform,
            "platform_label": platform_label,
            "priority": priority,
            "is_active": is_active,
            "is_primary": is_active,
            "enabled": True,
            "alpha_model": alpha_model,
            "quota_live": bool(q.get("live_available")),
            "quota_source": q.get("source"),
            "quota_source_label": q.get("source_label"),
            "five_hour_pct": fh_pct,
            "five_hour_resets_at": q.get("five_hour_resets_at"),
            "seven_day_pct": sd_pct,
            "seven_day_resets_at": q.get("seven_day_resets_at"),
            "peak_pct": peak_pct,
            "warning_95": False,
            "exhausted": False,
            "healthy": True,
            "has_quota_cap": True,
            "status": "healthy",
        }

    priority_chain = [
        _chain_entry("claude", "Wolfe · Claude", "claude", "Claude Code", 1, True, "claude-opus", 18.0, 24.0, 24.0),
        _chain_entry("neon", "Neon · Antigravity", "antigravity", "Antigravity (Gemini)", 2, False, "antigravity-pro", 6.5, 22.0, 22.0),
        _chain_entry("codex", "Codex · GPT", "codex", "Codex (OpenAI)", 3, False, "codex-gpt", 12.0, 19.5, 19.5),
    ]
    return {
        "effective_low_spend": False,
        "manual_low_spend": False,
        "auto_triggered": False,
        "auto_switch": True,
        "maintenance_mode": False,
        "daily_limit_usd": 40.0,
        "weekly_limit_usd": 200.0,
        "antigravity_weekly_limit_usd": 500.0,
        "codex_weekly_limit_usd": 250.0,
        "daily_pct": 18.0,
        "weekly_pct": 24.0,
        "peak_pct": 24.0,
        "primary_peak_pct": 24.0,
        "warning_95": False,
        "limit_reached": False,
        "low_spend_scope": "none",
        "active_pack": {
            "id": "claude",
            "name": "Wolfe · Claude",
            "platform": "claude",
            "platform_label": "Claude Code",
            "alpha_model": "claude-opus",
        },
        "active_platform": "claude",
        "active_platform_label": "Claude Code",
        "exhausted_platforms": [],
        "exhausted_packs": [],
        "healthy_failover_packs": [
            {"id": "neon", "name": "Neon · Antigravity", "platform": "antigravity", "platform_label": "Antigravity (Gemini)"},
            {"id": "codex", "name": "Codex · GPT", "platform": "codex", "platform_label": "Codex (OpenAI)"},
        ],
        "recommended_failover_pack": None,
        "failover_recommended": False,
        "priority_chain": priority_chain,
        "provider_quotas": quotas,
    }


def build_demo_usage(window: str = "7d") -> dict:
    today = datetime.date.today()
    spend_guard = build_demo_spend_guard()
    days = [(today - datetime.timedelta(days=i)).isoformat() for i in range(6, -1, -1)]
    daily_trend = []
    for idx, d in enumerate(days):
        pr_cost = round(1.8 + idx * 0.45, 2)
        saved = round(pr_cost * 15.2, 2)
        daily_trend.append({
            "date": d,
            "packrun_cost_usd": pr_cost,
            "saved_vs_claude_usd": saved,
            "claude_sub_equiv_usd": round(18.0 + idx * 2.1, 2),
            "claude_api_overage_usd": 0.0,
            "fallback_credit_usd": 0.0,
            "direct_api_usd": 0.0,
            "manual_overage_usd": 0.0,
            "overage_events": 0,
        })
    return {
        "window": window,
        "summary": {
            "total_cost_usd": 18.42,
            "packrun_cost_usd": 18.42,
            "claude_api_equiv_usd": 168.40,
            "projected_weekly_usd": 18.42,
            "projected_weekly_packrun_usd": 18.42,
            "packrun_observed_days": 7.0,
            "observed_days": 7.0,
            "cost_source": "ccr",
            "total_tokens": 28450000,
            "cache_read_tokens": 21900000,
            "cache_hit_pct": 85.4,
            "active_threads": 2,
            "total_threads": 19,
            "offload_pct": 78.2,
            "overage": {
                "total_overage_usd": 0.0,
                "fallback_credit_usd": 0.0,
                "direct_api_usd": 0.0,
                "manual_overage_usd": 0.0,
                "overage_events": 0,
                "overage_days": 0,
                "tracked_days": 7,
                "avg_overage_magnitude_usd": 0.0,
                "zero_overage_streak_days": 7,
                "net_savings_usd": 294.18,
                "status": "clean",
                "manual_entries": [],
            },
            "savings": {
                "packrun_actual_usd": 18.42,
                "claude_tier_equiv_usd": 312.60,
                "claude_opus_equiv_usd": 498.20,
                "saved_vs_tier_usd": 294.18,
                "saved_vs_opus_usd": 479.78,
                "pct_vs_tier": 94.1,
                "pct_vs_opus": 96.3,
                "weekly_actual_usd": 18.42,
                "weekly_tier_equiv_usd": 312.60,
                "weekly_opus_equiv_usd": 498.20,
                "weekly_saved_tier_usd": 294.18,
                "weekly_saved_opus_usd": 479.78,
                "ultra_quota_offload_pct": 65.0,
            },
        },
        "daily_trend": daily_trend,
        "provider_quotas": build_demo_provider_quotas(),
        "spend_guard": {
            "effective_low_spend": spend_guard["effective_low_spend"],
            "low_spend_scope": spend_guard["low_spend_scope"],
            "active_pack": spend_guard["active_pack"],
            "active_platform": spend_guard["active_platform"],
            "priority_chain": spend_guard["priority_chain"],
            "exhausted_platforms": spend_guard["exhausted_platforms"],
            "healthy_failover_packs": spend_guard["healthy_failover_packs"],
            "recommended_failover_pack": spend_guard["recommended_failover_pack"],
            "failover_recommended": spend_guard["failover_recommended"],
            "warning_95": spend_guard["warning_95"],
            "limit_reached": spend_guard["limit_reached"],
        },
        "pack_analytics_summary": _demo_pack_summary_for_usage(build_demo_pack_usage(window)),
        "by_model": [
            {
                "model": "DeepSeek v4.1 Flash",
                "provider": "OpenRouter",
                "total_threads": 9,
                "active_threads": 1,
                "requests": 184,
                "input_tokens": 11200000,
                "cache_read_tokens": 8900000,
                "cache_write_tokens": 0,
                "output_tokens": 1450000,
                "total_tokens": 21550000,
                "cache_hit_pct": 79.5,
                "est_cost_usd": 4.92,
                "projected_weekly_usd": 4.92,
                "claude_baseline": "Sonnet 5.5",
                "claude_equiv_usd": 142.10,
                "saved_usd": 137.18,
                "savings_pct": 96.5,
                "is_local": False,
                "is_subscription": False,
            },
            {
                "model": "GLM-5.4 Pro",
                "provider": "OpenRouter",
                "total_threads": 4,
                "active_threads": 0,
                "requests": 62,
                "input_tokens": 2800000,
                "cache_read_tokens": 2100000,
                "cache_write_tokens": 0,
                "output_tokens": 620000,
                "total_tokens": 5520000,
                "cache_hit_pct": 81.2,
                "est_cost_usd": 11.40,
                "projected_weekly_usd": 11.40,
                "claude_baseline": "Opus 5.5",
                "claude_equiv_usd": 170.50,
                "saved_usd": 159.10,
                "savings_pct": 93.3,
                "is_local": False,
                "is_subscription": False,
            },
            {
                "model": "Qwen4 35B-A3B (vLLM)",
                "provider": "Local GPU",
                "total_threads": 4,
                "active_threads": 0,
                "requests": 94,
                "input_tokens": 1200000,
                "cache_read_tokens": 900000,
                "cache_write_tokens": 0,
                "output_tokens": 280000,
                "total_tokens": 2380000,
                "cache_hit_pct": 91.0,
                "est_cost_usd": 0.0,
                "projected_weekly_usd": 0.0,
                "claude_baseline": "Haiku 5.5",
                "claude_equiv_usd": 12.40,
                "saved_usd": 12.40,
                "savings_pct": 100.0,
                "is_local": True,
                "is_subscription": False,
            },
            {
                "model": "Claude Opus 5.5",
                "provider": "Claude Sub",
                "total_threads": 2,
                "active_threads": 1,
                "requests": 48,
                "input_tokens": 420000,
                "cache_read_tokens": 10000000,
                "cache_write_tokens": 310000,
                "output_tokens": 190000,
                "total_tokens": 10920000,
                "cache_hit_pct": 93.2,
                "est_cost_usd": 168.40,
                "projected_weekly_usd": 168.40,
                "is_local": False,
                "is_subscription": True,
            },
        ],
    }


# Per-Pack performance & health analytics fixtures (wp-5vu). All synthetic,
# public-safe names. Window scaling (24h ~0.2x, 7d 1.0x, 30d 3.5x, all 5.0x)
# makes switching windows visibly update every number.
_DEMO_PACK_WINDOW_SCALES = {"24h": 0.2, "7d": 1.0, "30d": 3.5, "all": 5.0}
_DEMO_ROLE_ORDER = {"alpha": 0, "beta": 1, "pup": 2, "reviewer": 3}
_DEMO_PACK_PROJECT = {
    "project_id": "proj_demo_acme",
    "project_name": "Acme API",
    "slug": "acme-api",
}
_DEMO_SCALE_INT_KEYS = (
    "turn_count",
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "timed_output_tokens",
    "done_count",
    "blocked_count",
    "failed_count",
    "running_count",
)
_DEMO_SUM_INT_KEYS = (
    "run_count",
    "turn_count",
    "input_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "output_tokens",
    "total_tokens",
    "timed_output_tokens",
    "done_count",
    "blocked_count",
    "failed_count",
    "running_count",
)
_DEMO_PACK_SPECS = (
    {
        "pack_id": "pack_neon",
        "pack_name": "Neon Pack",
        "model_stack_id": "neon",
        "color": "#5bc0eb",
        "bead_counts": {"24h": 2, "7d": 9, "30d": 15, "all": 17},
        "bead_durations": [
            3600.0, 5400.0, 7200.0, 4800.0, 9000.0, 6600.0, 8400.0, 5100.0,
            7800.0, 4200.0, 6000.0, 9600.0, 5700.0, 7500.0, 4500.0, 8100.0, 6300.0,
        ],
        "slices": (
            {
                "role": "alpha",
                "resolved_model": "OpenRouter/google/gemini-3.1-pro-preview",
                "model_alias": "antigravity-pro",
                "model_label": "Gemini Neon (High)",
                "run_count": 5, "turn_count": 38,
                "input_tokens": 1240000, "cache_read_tokens": 980000,
                "cache_write_tokens": 62000, "output_tokens": 168000,
                "total_cost_usd": 1.94,
                "timed_output_tokens": 150000, "timed_duration_s": 2600.0,
                "done_count": 4, "blocked_count": 1, "failed_count": 0, "running_count": 0,
            },
            {
                "role": "beta",
                "resolved_model": "OpenRouter/qwen/qwen4-35b-a3b",
                "model_alias": "qwen4-35b-a3b",
                "model_label": "Qwen4 35B-A3B",
                "run_count": 9, "turn_count": 54,
                "input_tokens": 2850000, "cache_read_tokens": 2240000,
                "cache_write_tokens": 40000, "output_tokens": 415000,
                "total_cost_usd": 1.62,
                "timed_output_tokens": 380000, "timed_duration_s": 7900.0,
                "done_count": 8, "blocked_count": 1, "failed_count": 0, "running_count": 0,
            },
            {
                "role": "beta",
                "resolved_model": "OpenRouter/google/gemini-3.1-flash",
                "model_alias": "antigravity-flash",
                "model_label": "Gemini Helium",
                "run_count": 6, "turn_count": 31,
                "input_tokens": 940000, "cache_read_tokens": 760000,
                "cache_write_tokens": 28000, "output_tokens": 122000,
                "total_cost_usd": 0.88,
                "timed_output_tokens": 110000, "timed_duration_s": 2400.0,
                "done_count": 6, "blocked_count": 0, "failed_count": 0, "running_count": 0,
            },
            {
                "role": "pup",
                "resolved_model": "basalt/qwen4-35b-a3b",
                "model_alias": "local-basalt",
                "model_label": "Qwen4 35B-A3B (Basalt)",
                "run_count": 12, "turn_count": 66,
                "input_tokens": 1620000, "cache_read_tokens": 1310000,
                "cache_write_tokens": 18000, "output_tokens": 296000,
                "total_cost_usd": 0.0,
                "timed_output_tokens": 296000, "timed_duration_s": 1950.0,
                "done_count": 11, "blocked_count": 0, "failed_count": 1, "running_count": 0,
            },
            {
                "role": "pup",
                "resolved_model": "OpenRouter/qwen/qwen4-35b-a3b",
                "model_alias": "qwen4-35b-a3b",
                "model_label": "Qwen4 35B-A3B",
                "run_count": 10, "turn_count": 47,
                "input_tokens": 1980000, "cache_read_tokens": 1560000,
                "cache_write_tokens": 22000, "output_tokens": 254000,
                "total_cost_usd": 0.74,
                "timed_output_tokens": 235000, "timed_duration_s": 5300.0,
                "done_count": 9, "blocked_count": 1, "failed_count": 0, "running_count": 0,
            },
        ),
    },
    {
        "pack_id": "pack_claude",
        "pack_name": "Claude Pack",
        "model_stack_id": "claude",
        "color": "#e89c52",
        "bead_counts": {"24h": 1, "7d": 6, "30d": 10, "all": 12},
        "bead_durations": [
            2400.0, 3900.0, 5100.0, 3300.0, 6600.0, 4800.0,
            7200.0, 4200.0, 5700.0, 3600.0, 6900.0, 4500.0,
        ],
        "slices": (
            {
                "role": "alpha",
                "resolved_model": "claude-opus-5.5",
                "model_alias": "claude-opus",
                "model_label": "Claude Opus 5.5",
                "run_count": 4, "turn_count": 29,
                "input_tokens": 180000, "cache_read_tokens": 2950000,
                "cache_write_tokens": 210000, "output_tokens": 96000,
                "total_cost_usd": 3.20,
                "timed_output_tokens": 88000, "timed_duration_s": 2050.0,
                "done_count": 3, "blocked_count": 0, "failed_count": 0, "running_count": 1,
            },
            {
                "role": "beta",
                "resolved_model": "claude-sonnet-5.5",
                "model_alias": "claude-sonnet",
                "model_label": "Claude Sonnet 5.5",
                "run_count": 7, "turn_count": 44,
                "input_tokens": 240000, "cache_read_tokens": 3600000,
                "cache_write_tokens": 260000, "output_tokens": 138000,
                "total_cost_usd": 1.86,
                "timed_output_tokens": 126000, "timed_duration_s": 3100.0,
                "done_count": 6, "blocked_count": 1, "failed_count": 0, "running_count": 0,
            },
            {
                "role": "reviewer",
                "resolved_model": "OpenRouter/z-ai/glm-5.4",
                "model_alias": "glm-pro",
                "model_label": "GLM-5.4",
                "run_count": 5, "turn_count": 18,
                "input_tokens": 420000, "cache_read_tokens": 310000,
                "cache_write_tokens": 12000, "output_tokens": 58000,
                "total_cost_usd": 0.94,
                "timed_output_tokens": 54000, "timed_duration_s": 1500.0,
                "done_count": 4, "blocked_count": 0, "failed_count": 1, "running_count": 0,
            },
        ),
    },
    {
        "pack_id": "pack_codex",
        "pack_name": "Codex Pack",
        "model_stack_id": "codex",
        "color": "#6bc48c",
        "bead_counts": {"24h": 0, "7d": 4, "30d": 10, "all": 14},
        "bead_durations": [
            4200.0, 6100.0, 5300.0, 7000.0, 4800.0, 6600.0, 5700.0, 7800.0,
            4500.0, 6300.0, 5400.0, 7200.0, 4800.0, 6000.0, 5100.0,
        ],
        "slices": (
            {
                "role": "alpha",
                "resolved_model": "OpenRouter/openai/gpt-5-codex",
                "model_alias": "codex-gpt",
                "model_label": "GPT-5 Codex",
                "run_count": 3, "turn_count": 16,
                "input_tokens": 560000, "cache_read_tokens": 410000,
                "cache_write_tokens": 24000, "output_tokens": 74000,
                "total_cost_usd": 1.12,
                "timed_output_tokens": 68000, "timed_duration_s": 1700.0,
                "done_count": 2, "blocked_count": 1, "failed_count": 0, "running_count": 0,
            },
            {
                "role": "pup",
                "resolved_model": "OpenRouter/openai/gpt-5-mini",
                "model_alias": "gpt-5-mini",
                "model_label": "GPT-5 Mini",
                "run_count": 4, "turn_count": 21,
                "input_tokens": 610000, "cache_read_tokens": 450000,
                "cache_write_tokens": 16000, "output_tokens": 88000,
                "total_cost_usd": 0.38,
                "timed_output_tokens": 82000, "timed_duration_s": 2300.0,
                "done_count": 4, "blocked_count": 0, "failed_count": 0, "running_count": 0,
            },
        ),
    },
)


def _scale_demo_slice(spec, scale):
    """Scale a base (7d) slice spec by the window factor; counts stay whole."""
    scaled = dict(spec)
    base_runs = int(spec.get("run_count", 0) or 0)
    scaled["run_count"] = max(1, round(base_runs * scale)) if base_runs else 0
    for key in _DEMO_SCALE_INT_KEYS:
        scaled[key] = round(int(spec.get(key, 0) or 0) * scale)
    scaled["total_cost_usd"] = round(float(spec.get("total_cost_usd", 0.0) or 0.0) * scale, 4)
    scaled["timed_duration_s"] = round(float(spec.get("timed_duration_s", 0.0) or 0.0) * scale, 1)
    scaled["total_tokens"] = (
        scaled["input_tokens"]
        + scaled["cache_read_tokens"]
        + scaled["cache_write_tokens"]
        + scaled["output_tokens"]
    )
    return scaled


def _sum_demo_scaled(items):
    """Sum scaled slice (or pack) counter dicts into one raw accumulator."""
    acc = {key: 0 for key in _DEMO_SUM_INT_KEYS}
    acc["total_cost_usd"] = 0.0
    acc["timed_duration_s"] = 0.0
    for item in items:
        for key in _DEMO_SUM_INT_KEYS:
            acc[key] += item.get(key, 0)
        acc["total_cost_usd"] += float(item.get("total_cost_usd", 0.0) or 0.0)
        acc["timed_duration_s"] += float(item.get("timed_duration_s", 0.0) or 0.0)
    acc["total_cost_usd"] = round(acc["total_cost_usd"], 4)
    acc["timed_duration_s"] = round(acc["timed_duration_s"], 1)
    return acc


def _finalize_demo_metrics(acc):
    """Derived metric keys from raw counters — same shape as the live analytics."""
    cache_denom = acc["input_tokens"] + acc["cache_read_tokens"] + acc["cache_write_tokens"]
    terminal = acc["done_count"] + acc["blocked_count"] + acc["failed_count"]
    return {
        "run_count": acc["run_count"],
        "turn_count": acc["turn_count"],
        "input_tokens": acc["input_tokens"],
        "cached_tokens": acc["cache_read_tokens"],
        "cache_read_tokens": acc["cache_read_tokens"],
        "cache_write_tokens": acc["cache_write_tokens"],
        "output_tokens": acc["output_tokens"],
        "total_tokens": acc["total_tokens"],
        "total_cost_usd": acc["total_cost_usd"],
        "cache_hit_pct": (
            round((acc["cache_read_tokens"] / cache_denom) * 100.0, 1) if cache_denom > 0 else 0.0
        ),
        "avg_output_tok_s": (
            round(acc["timed_output_tokens"] / acc["timed_duration_s"], 1)
            if acc["timed_duration_s"] > 0 and acc["timed_output_tokens"] > 0
            else None
        ),
        "done_count": acc["done_count"],
        "blocked_count": acc["blocked_count"],
        "failed_count": acc["failed_count"],
        "running_count": acc["running_count"],
        "terminal_count": terminal,
        "pass_rate_pct": round((acc["done_count"] / terminal) * 100.0, 1) if terminal > 0 else None,
        "block_rate_pct": round((acc["blocked_count"] / terminal) * 100.0, 1) if terminal > 0 else None,
        "fail_rate_pct": round((acc["failed_count"] / terminal) * 100.0, 1) if terminal > 0 else None,
    }


def build_demo_pack_usage(window: str = "7d", project_id: str | None = None) -> dict:
    """Per-Pack performance & health analytics for Demo Mode (wp-5vu).

    Fully synthetic fixture shaped exactly like the live
    ``_compute_pack_usage_analytics`` response: one record per Pack with a
    role/model breakdown, plus a fleet-wide summary. ``project_id`` matches the
    demo project id or slug (case-insensitive); anything else returns empty
    lists so filtered views render an honest zero state.
    """
    if window not in _DEMO_PACK_WINDOW_SCALES:
        window = "7d"
    scale = _DEMO_PACK_WINDOW_SCALES[window]
    project_filter = str(project_id or "").strip() or None
    proj = _DEMO_PACK_PROJECT
    if project_filter:
        in_scope = project_filter == proj["project_id"] or project_filter.lower() == proj["slug"]
    else:
        in_scope = True
    now_iso = (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )

    pack_specs = _DEMO_PACK_SPECS if in_scope else ()
    packs_out = []
    pack_accs = []
    all_bead_durations = []
    for pack_spec in pack_specs:
        scaled_slices = [_scale_demo_slice(sl, scale) for sl in pack_spec["slices"]]
        pack_acc = _sum_demo_scaled(scaled_slices)
        pack_accs.append(pack_acc)

        breakdown = []
        for sl in scaled_slices:
            rm = str(sl["resolved_model"])
            is_local = rm.startswith("basalt/") or rm.startswith("vllm/") or sl["model_alias"] in ("local-basalt", "local-vllm")
            is_sub = rm.startswith("claude-") or rm.startswith("gpt-")
            provider = "Local GPU" if is_local else ("Claude Sub" if rm.startswith("claude-") else ("Codex" if rm.startswith("gpt-") else "OpenRouter"))
            rec = {
                "project_id": proj["project_id"],
                "project_name": proj["project_name"],
                "pack_id": pack_spec["pack_id"],
                "pack_name": pack_spec["pack_name"],
                "model_stack_id": pack_spec["model_stack_id"],
                "color": pack_spec["color"],
                "role": sl["role"],
                "resolved_model": sl["resolved_model"],
                "model_alias": sl["model_alias"],
                "model_label": sl["model_label"],
                "provider": provider,
                "is_local": is_local,
                "is_subscription": is_sub,
            }
            rec.update(_finalize_demo_metrics(sl))
            breakdown.append(rec)
        breakdown.sort(
            key=lambda r: (_DEMO_ROLE_ORDER.get(r["role"], 99), -r["total_cost_usd"], -r["total_tokens"])
        )

        durations = pack_spec["bead_durations"][: pack_spec["bead_counts"].get(window, 0)]
        all_bead_durations.extend(durations)
        pack_rec = {
            "project_id": proj["project_id"],
            "project_name": proj["project_name"],
            "pack_id": pack_spec["pack_id"],
            "pack_name": pack_spec["pack_name"],
            "model_stack_id": pack_spec["model_stack_id"],
            "color": pack_spec["color"],
            "role": None,
            "resolved_model": None,
        }
        pack_rec.update(_finalize_demo_metrics(pack_acc))
        pack_rec["beads_closed_count"] = len(durations)
        pack_rec["avg_bead_clear_s"] = round(sum(durations) / len(durations), 1) if durations else None
        pack_rec["median_bead_clear_s"] = (
            round(float(statistics.median(durations)), 1) if durations else None
        )
        pack_rec["breakdown"] = breakdown
        packs_out.append(pack_rec)

    packs_out.sort(
        key=lambda r: (r["total_cost_usd"], r["total_tokens"], r["run_count"], r["beads_closed_count"]),
        reverse=True,
    )

    sum_acc = _sum_demo_scaled(pack_accs)
    cache_denom = sum_acc["input_tokens"] + sum_acc["cache_read_tokens"] + sum_acc["cache_write_tokens"]
    terminal = sum_acc["done_count"] + sum_acc["blocked_count"] + sum_acc["failed_count"]
    summary = {
        "pack_count": len(packs_out),
        "run_count": sum_acc["run_count"],
        "turn_count": sum_acc["turn_count"],
        "total_cost_usd": sum_acc["total_cost_usd"],
        "input_tokens": sum_acc["input_tokens"],
        "cached_tokens": sum_acc["cache_read_tokens"],
        "output_tokens": sum_acc["output_tokens"],
        "total_tokens": sum_acc["total_tokens"],
        "cache_hit_pct": (
            round((sum_acc["cache_read_tokens"] / cache_denom) * 100.0, 1) if cache_denom > 0 else 0.0
        ),
        "avg_output_tok_s": (
            round(sum_acc["timed_output_tokens"] / sum_acc["timed_duration_s"], 1)
            if sum_acc["timed_duration_s"] > 0 and sum_acc["timed_output_tokens"] > 0
            else None
        ),
        "done_count": sum_acc["done_count"],
        "blocked_count": sum_acc["blocked_count"],
        "failed_count": sum_acc["failed_count"],
        "pass_rate_pct": round((sum_acc["done_count"] / terminal) * 100.0, 1) if terminal > 0 else None,
        "block_rate_pct": round((sum_acc["blocked_count"] / terminal) * 100.0, 1) if terminal > 0 else None,
        "beads_closed_count": len(all_bead_durations),
        "avg_bead_clear_s": (
            round(sum(all_bead_durations) / len(all_bead_durations), 1) if all_bead_durations else None
        ),
        "median_bead_clear_s": (
            round(float(statistics.median(all_bead_durations)), 1) if all_bead_durations else None
        ),
    }

    return {
        "ok": True,
        "window": window,
        "project_id": project_filter,
        "generated_at": now_iso,
        "projects": (
            [{"project_id": proj["project_id"], "project_name": proj["project_name"]}] if in_scope else []
        ),
        "summary": summary,
        "packs": packs_out,
    }


def _demo_pack_summary_for_usage(pack_usage):
    """Concise pack-analytics summary for the demo /api/usage payload."""
    if not isinstance(pack_usage, dict):
        return {}
    summary = pack_usage.get("summary") if isinstance(pack_usage.get("summary"), dict) else {}
    packs = pack_usage.get("packs") if isinstance(pack_usage.get("packs"), list) else []
    top_packs = []
    for p in packs[:5]:
        if not isinstance(p, dict):
            continue
        top_packs.append({
            "project_id": p.get("project_id"),
            "project_name": p.get("project_name"),
            "pack_id": p.get("pack_id"),
            "pack_name": p.get("pack_name"),
            "model_stack_id": p.get("model_stack_id"),
            "color": p.get("color"),
            "total_cost_usd": p.get("total_cost_usd"),
            "total_tokens": p.get("total_tokens"),
            "run_count": p.get("run_count"),
            "avg_output_tok_s": p.get("avg_output_tok_s"),
            "pass_rate_pct": p.get("pass_rate_pct"),
            "beads_closed_count": p.get("beads_closed_count"),
        })
    return {
        "window": pack_usage.get("window"),
        "pack_count": summary.get("pack_count", len(packs)),
        "summary": summary,
        "top_packs": top_packs,
    }


# ---------------------------------------------------------------------------
# Multi-Pack projects: quota failover, simultaneous routing & merge preview
# (wp-x0m). All synthetic, public-safe names; never a private app name.
# ---------------------------------------------------------------------------

#: Thread -> project map for the demo sessions that belong to a demo project.
#: ``harness:demo-neon-alpha`` works in ``~/projects/acme-web``, which is not a
#: demo project, so it deliberately stays unmapped.
_DEMO_THREAD_PROJECTS = {
    "claude:demo-wolfe-main": "proj_demo_acme",
    "claude:demo-beta-api": "proj_demo_acme",
    "harness:demo-pup-tests": "proj_demo_acme",
    "harness:demo-pup-review": "proj_demo_acme",
    "harness:demo-scout-local": "proj_demo_acme",
}

#: Thread -> Pack map, so each Pack's ``thread_count``/``running_count`` mirrors
#: the sessions the UI will actually render beside it.
_DEMO_THREAD_PACKS = {
    "claude:demo-wolfe-main": "pack_neon",
    "claude:demo-beta-api": "pack_claude",
    "harness:demo-pup-tests": "pack_claude",
    "harness:demo-pup-review": "pack_claude",
    "harness:demo-scout-local": "pack_local",
}


def _demo_pack(
    pack_id,
    *,
    slug,
    name,
    color,
    model_stack_id,
    state,
    priority,
    concurrency_cap,
    lead_alpha_handle,
    lead_thread_id=None,
    quota,
    label_affinity=None,
    thread_count=0,
    running_count=0,
    spend_usd=0.0,
    api_spend_usd=0.0,
):
    """Build one canonical v3 Pack dict for the demo projects."""
    return {
        "id": pack_id,
        "slug": slug,
        "name": name,
        "color": color,
        "model_stack_id": model_stack_id,
        "lead_alpha_handle": lead_alpha_handle,
        "lead_thread_id": lead_thread_id,
        "state": state,
        "priority": priority,
        "concurrency_cap": concurrency_cap,
        "label_affinity": list(label_affinity or []),
        "legacy_slugs": [],
        "worktree_prefix": "%s-" % slug,
        "quota": dict(quota),
        "thread_count": thread_count,
        "running_count": running_count,
        "spend_usd": spend_usd,
        "api_spend_usd": api_spend_usd,
        "thread_ids": [],
        "lead_alpha": None,
    }


_DEMO_QUOTA_NEON = {
    "platform": "antigravity",
    "quota_live": True,
    "source_label": "Antigravity Live (agy CLI)",
    "five_hour_pct": 92.0,
    "seven_day_pct": 64.0,
    "peak_pct": 92.0,
    "has_quota_cap": True,
    "exhausted": False,
    "threshold_hit": True,
    "warning": True,
    "healthy": False,
    "status": "threshold",
}

_DEMO_QUOTA_CLAUDE = {
    "platform": "claude",
    "quota_live": True,
    "source_label": "Claude Code Live (OAuth)",
    "five_hour_pct": 18.0,
    "seven_day_pct": 28.0,
    "peak_pct": 28.0,
    "has_quota_cap": True,
    "exhausted": False,
    "threshold_hit": False,
    "warning": False,
    "healthy": True,
    "status": "healthy",
}

_DEMO_QUOTA_CODEX = {
    "platform": "codex",
    "quota_live": True,
    "source_label": "Codex Live (OAuth)",
    "five_hour_pct": 11.0,
    "seven_day_pct": 34.0,
    "peak_pct": 34.0,
    "has_quota_cap": True,
    "exhausted": False,
    "threshold_hit": False,
    "warning": False,
    "healthy": True,
    "status": "healthy",
}

_DEMO_QUOTA_LOCAL = {
    "platform": "local",
    "quota_live": False,
    "source_label": "Local GPU ($0)",
    "five_hour_pct": None,
    "seven_day_pct": None,
    "peak_pct": 0.0,
    "has_quota_cap": False,
    "exhausted": False,
    "threshold_hit": False,
    "warning": False,
    "healthy": True,
    "status": "uncapped",
}

_DEMO_NO_FAILOVER = {
    "triggered": False,
    "trigger_code": "",
    "reason": "",
    "auto_failover": False,
    "threshold_pct": 90,
    "human_only_blocked": False,
    "should_auto_failover": False,
    "show_banner": False,
    "primary_pack_id": None,
    "primary_pack_name": None,
    "primary_pack_slug": None,
    "primary_peak_pct": None,
    "next_pack_id": None,
    "next_pack_name": None,
    "next_pack_slug": None,
    "next_pack_color": None,
    "next_pack_peak_pct": None,
    "drain_recommended_state": "draining",
}


def _demo_project(
    *,
    project_id,
    slug,
    name,
    color,
    root_cwd,
    packs,
    primary_pack_id,
    pack_policy,
    failover_status,
    recent_failover_events=None,
    thread_count=0,
    running_count=0,
    spend_usd=0.0,
    api_spend_usd=0.0,
    status="active",
    isolation_mode="write_fenced",
    legacy_slug_aliases=None,
):
    """Build one canonical v3 project dict (already enriched, as Demo Mode serves it)."""
    primary = next((p for p in packs if p["id"] == primary_pack_id), packs[0] if packs else {})
    thread_packs = {
        tid: pk
        for tid, pk in _DEMO_THREAD_PACKS.items()
        if _DEMO_THREAD_PROJECTS.get(tid) == project_id
    }
    for pack in packs:
        pack["thread_ids"] = [tid for tid, pk in thread_packs.items() if pk == pack["id"]]
    return {
        "id": project_id,
        "version": 3,
        "slug": slug,
        "name": name,
        "color": color,
        "root_cwd": root_cwd,
        "status": status,
        "isolation_mode": isolation_mode,
        "model_stack_id": primary.get("model_stack_id"),
        "lead_alpha_handle": primary.get("lead_alpha_handle"),
        "lead_thread_id": primary.get("lead_thread_id"),
        "lead_alpha": None,
        "pack_policy": dict(pack_policy),
        "primary_pack_id": primary_pack_id,
        "packs": packs,
        "thread_packs": {
            tid: pk
            for tid, pk in _DEMO_THREAD_PACKS.items()
            if _DEMO_THREAD_PROJECTS.get(tid) == project_id
        },
        "legacy_slug_aliases": list(legacy_slug_aliases or []),
        "failover_status": dict(failover_status),
        "recent_failover_events": list(recent_failover_events or []),
        "pending_stack_proposal": None,
        "effective_overrides": {},
        "unread_inbox_count": 0,
        "fence_warning_count": 0,
        "thread_count": thread_count,
        "running_count": running_count,
        "spend_usd": spend_usd,
        "api_spend_usd": api_spend_usd,
        "last_activity_at": "2026-12-17T22:50:00Z",
        "thread_ids": [
            tid for tid, pid in _DEMO_THREAD_PROJECTS.items() if pid == project_id
        ],
    }


def build_demo_projects() -> dict:
    """Rich multi-Pack demo projects covering failover, simultaneous and single modes.

    Returns the same ``{"projects": [...], "thread_projects": {...}}`` envelope
    ``/api/projects`` serves, so Demo Mode screenshots show real Pack cards,
    per-Pack quota rings, the failover banner and label-affinity routing hints.
    """
    acme = _demo_project(
        project_id="proj_demo_acme",
        slug="acme-api",
        name="Acme API",
        color="#5bc0eb",
        root_cwd="~/projects/acme-api",
        primary_pack_id="pack_neon",
        pack_policy={
            "mode": "failover",
            "auto_failover": False,
            "failover_quota_pct": 90,
            "routing": "priority_or_label",
        },
        packs=[
            _demo_pack(
                "pack_neon",
                slug="neon",
                name="Neon",
                color="#5bc0eb",
                model_stack_id="neon",
                state="active",
                priority=1,
                concurrency_cap=3,
                lead_alpha_handle="wolfe",
                lead_thread_id="claude:demo-wolfe-main",
                quota=_DEMO_QUOTA_NEON,
                thread_count=1,
                running_count=1,
                spend_usd=2.14,
            ),
            _demo_pack(
                "pack_claude",
                slug="claude",
                name="Claude",
                color="#e89c52",
                model_stack_id="claude",
                state="standby",
                priority=2,
                concurrency_cap=3,
                lead_alpha_handle="lyra",
                quota=_DEMO_QUOTA_CLAUDE,
                thread_count=3,
                spend_usd=1.92,
                api_spend_usd=0.0,
            ),
            _demo_pack(
                "pack_local",
                slug="local",
                name="Local 5090",
                color="#6bc48c",
                model_stack_id="local-qwen4",
                state="standby",
                priority=3,
                concurrency_cap=4,
                lead_alpha_handle="fenrir",
                quota=_DEMO_QUOTA_LOCAL,
                thread_count=1,
            ),
        ],
        failover_status={
            "triggered": True,
            "trigger_code": "quota_threshold",
            "reason": "Primary pack Neon hit 92.0% quota (threshold 90%)",
            "policy_mode": "failover",
            "auto_failover": False,
            "threshold_pct": 90,
            "human_only_blocked": False,
            "should_auto_failover": False,
            "show_banner": True,
            "primary_pack_id": "pack_neon",
            "primary_pack_name": "Neon",
            "primary_pack_slug": "neon",
            "primary_peak_pct": 92.0,
            "next_pack_id": "pack_claude",
            "next_pack_name": "Claude",
            "next_pack_slug": "claude",
            "next_pack_color": "#e89c52",
            "next_pack_peak_pct": 28.0,
            "drain_recommended_state": "draining",
        },
        recent_failover_events=[
            {
                "id": "evt_demo0001",
                "event": "pack_failover",
                "project_id": "proj_demo_acme",
                "from_pack_id": "pack_claude",
                "to_pack_id": "pack_neon",
                "to_pack_slug": "neon",
                "reason": "Scheduled rotation to Neon",
                "actor": "human",
                "trigger": "manual",
                "timestamp": "2026-12-19T18:00:00Z",
            }
        ],
        thread_count=5,
        running_count=1,
        spend_usd=4.06,
    )

    harbor = _demo_project(
        project_id="proj_demo_harbor",
        slug="harbor-web",
        name="Harbor Web",
        color="#6bc48c",
        root_cwd="~/projects/harbor-web",
        primary_pack_id="pack_claude",
        pack_policy={
            "mode": "simultaneous",
            "auto_failover": False,
            "failover_quota_pct": 90,
            "routing": "priority_or_label",
        },
        packs=[
            _demo_pack(
                "pack_claude",
                slug="claude",
                name="Claude",
                color="#e89c52",
                model_stack_id="claude",
                state="active",
                priority=1,
                concurrency_cap=3,
                lead_alpha_handle="lyra",
                quota=_DEMO_QUOTA_CLAUDE,
                label_affinity=["backend", "api"],
                spend_usd=0.86,
            ),
            _demo_pack(
                "pack_codex",
                slug="codex",
                name="Codex",
                color="#b494ef",
                model_stack_id="codex",
                state="active",
                priority=2,
                concurrency_cap=3,
                lead_alpha_handle="koda",
                quota=_DEMO_QUOTA_CODEX,
                label_affinity=["ui", "docs"],
                spend_usd=0.41,
            ),
        ],
        failover_status={**_DEMO_NO_FAILOVER, "policy_mode": "simultaneous"},
        thread_count=0,
        running_count=0,
        spend_usd=1.27,
    )

    legacy = _demo_project(
        project_id="proj_demo_acme_legacy",
        slug="acme-api-legacy",
        name="Acme API Legacy",
        color="#b494ef",
        root_cwd="~/projects/acme-api",
        primary_pack_id="pack_codex",
        pack_policy={
            "mode": "single",
            "auto_failover": False,
            "failover_quota_pct": 90,
            "routing": "priority_or_label",
        },
        packs=[
            _demo_pack(
                "pack_codex",
                slug="codex",
                name="Codex",
                color="#b494ef",
                model_stack_id="codex",
                state="active",
                priority=1,
                concurrency_cap=3,
                lead_alpha_handle="koda",
                quota=_DEMO_QUOTA_CODEX,
            ),
        ],
        failover_status={**_DEMO_NO_FAILOVER, "policy_mode": "single"},
        thread_count=2,
        running_count=0,
        spend_usd=0.32,
    )

    return {
        "projects": [acme, harbor, legacy],
        "thread_projects": dict(_DEMO_THREAD_PROJECTS),
    }


def build_demo_merge_preview(
    target_project_id, source_project_ids, *, pack_assignments=None, pack_policy_mode=None
) -> dict:
    """Dry-run zero-loss consolidation preview for Demo Mode ``POST /api/projects/merge``.

    Mirrors the shape of ``projects.merge_projects(..., dry_run=True)`` without
    touching any state, so the merge dialog can be previewed in Demo Mode while
    the real merge stays ``403 read-only``. Raises ``LookupError`` for an unknown
    project id and ``ValueError`` for a malformed source list.
    """
    state = build_demo_projects()
    by_id = {p["id"]: p for p in state["projects"]}

    target_id = str(target_project_id or "").strip()
    if target_id not in by_id:
        raise LookupError("Project not found: %s" % (target_id or target_project_id))
    if not isinstance(source_project_ids, (list, tuple)):
        raise ValueError("source_project_ids must be a non-empty list of project ids")

    source_ids: list = []
    for item in source_project_ids:
        sid = str(item or "").strip()
        if not sid:
            raise ValueError("Invalid source project id: %r" % (item,))
        if sid not in by_id:
            raise LookupError("Project not found: %s" % sid)
        if sid not in source_ids:
            source_ids.append(sid)
    if not source_ids:
        raise ValueError("source_project_ids must be a non-empty list of project ids")
    if target_id in source_ids:
        raise ValueError("Target project cannot also be a source project")

    target = by_id[target_id]
    assignments = pack_assignments if isinstance(pack_assignments, dict) else {}

    resulting_packs = [dict(p) for p in (target.get("packs") or [])]
    used_slugs = {str(p.get("slug") or "") for p in resulting_packs}
    legacy_aliases = list(target.get("legacy_slug_aliases") or [])
    total_threads = 0

    for sid in source_ids:
        src = by_id[sid]
        total_threads += int(src.get("thread_count") or 0)
        src_packs = src.get("packs") or []
        primary_src = next(
            (p for p in src_packs if p.get("id") == src.get("primary_pack_id")),
            src_packs[0] if src_packs else None,
        )
        if primary_src is None:
            continue
        folded = dict(primary_src)
        cfg = assignments.get(sid) if isinstance(assignments.get(sid), dict) else {}
        for key in ("name", "slug", "color", "state", "priority", "concurrency_cap", "label_affinity"):
            if key in cfg:
                folded[key] = cfg[key]
        if "state" not in cfg:
            folded["state"] = "active" if pack_policy_mode == "simultaneous" else "standby"
        base_slug = str(folded.get("slug") or src.get("slug") or "pack").strip()
        slug = base_slug
        suffix = 2
        while slug in used_slugs:
            slug = "%s-%s-%d" % (base_slug, src.get("slug") or "src", suffix)
            suffix += 1
        used_slugs.add(slug)
        folded["slug"] = slug
        folded["id"] = "pack_%s" % slug
        folded["worktree_prefix"] = "%s-" % slug
        resulting_packs.append(folded)

        alias = str(src.get("slug") or "").strip()
        if alias and alias not in legacy_aliases:
            legacy_aliases.append(alias)

    if pack_policy_mode:
        effective_mode = str(pack_policy_mode).strip().lower()
    else:
        effective_mode = str((target.get("pack_policy") or {}).get("mode") or "single")

    packs_added = resulting_packs[len(target.get("packs") or []):]
    aliases_added = [a for a in legacy_aliases if a not in (target.get("legacy_slug_aliases") or [])]
    preview_proj = dict(target)
    preview_proj["packs"] = resulting_packs
    preview_proj["pack_policy"] = {
        **(target.get("pack_policy") or {}),
        "mode": effective_mode,
    }
    preview_proj["legacy_slug_aliases"] = legacy_aliases

    return {
        "ok": True,
        "dry_run": True,
        "demo_mode": True,
        "target_project_id": target_id,
        "source_project_ids": list(source_ids),
        "pack_policy_mode": effective_mode,
        "resulting_packs": resulting_packs,
        "legacy_slug_aliases": legacy_aliases,
        "preview": {
            "project": preview_proj,
            "packs_added": packs_added,
            "threads_remapped": total_threads,
            "beads_links_merged": 3 * len(source_ids),
            "permission_rules_merged": 2 * len(source_ids),
            "inbox_messages_merged": len(source_ids),
            "aliases_added": aliases_added,
        },
        "counts": {
            "packs_added": len(packs_added),
            "threads_remapped": total_threads,
            "bead_links_merged": 3 * len(source_ids),
            "permission_rules_added": 2 * len(source_ids),
            "inbox_messages_merged": len(source_ids),
            "legacy_aliases_added": len(aliases_added),
        },
    }


DEMO_HARDWARE = {
    "os": "Windows",
    "arch": "AMD64",
    "cpu_cores": 16,
    "ram_gb": 64.0,
    "gpu_name": "NVIDIA GeForce RTX 4090",
    "vram_gb": 24.0,
    "unified_memory": False,
    "effective_vram_gb": 24.0,
    "gpus": [{"name": "NVIDIA GeForce RTX 4090", "vram_gb": 24.0}],
    "tier": "workstation",
    "local_runtimes": {
        "vllm": {"available": True, "url": "http://127.0.0.1:8100/v1/models", "models": ["qwen4-35b-a3b"], "detail": "Listening (1 models)"},
        "basalt": {"available": True, "url": "http://127.0.0.1:8085/v1/models", "models": ["qwen4-35b-a3b"], "detail": "Listening (1 models)"},
    },
}
