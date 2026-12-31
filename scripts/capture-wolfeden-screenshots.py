"""Capture sanitized, high-craft Desktop WolfeDen UI screenshots for wolfepack.dev.

Boots an ephemeral WolfeDen server with ``--demo-data`` on a free localhost port
(100% synthetic demo fixtures — zero personal paths, keys, or live sessions),
captures Retina (1.5x, 2160x1350) Dark & Light Desktop screenshots showcasing
WolfeDen's core interactive tools into ``site/static/``, and shuts down cleanly:

  1. ``wolfeden-chat-{dark,light}.jpg``   — Command Post & HTML executive report cards
  2. ``wolfeden-cards-{dark,light}.jpg``  — Interactive Action Cards & Tier-3 approvals
  3. ``wolfeden-bridge-{dark,light}.jpg`` — Cross-project #bridge & Dispatch Cards
  4. ``wolfeden-tasks-{dark,light}.jpg``  — Tasks & Beads Cockpit (Board view)
  5. ``wolfeden-fleet-{dark,light}.jpg``  — Pack Usage & Free Local GPU savings
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

from playwright.sync_api import sync_playwright

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SERVER_PY = REPO_ROOT / "packages" / "wolfeden" / "server.py"
OUT_DIR = REPO_ROOT / "site" / "static"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_health(base_url: str, timeout_s: float = 25.0) -> None:
    deadline = time.monotonic() + timeout_s
    last_err = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/api/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:
            last_err = exc
        time.sleep(0.25)
    raise RuntimeError(f"WolfeDen demo server did not become healthy: {last_err}")


_DEN_LEAD_THREAD_ID = "harness:demo-den-lead"
_CARDS_THREAD_ID = "claude:demo-wolfe-main"
_BRIDGE_THREAD_ID = "harness:demo-bridge-ops"

_DEMO_DEN_LEAD_OBJ = {
    "version": 1,
    "alpha_handle": "sara",
    "thread_id": _DEN_LEAD_THREAD_ID,
    "model_stack_id": "neon",
    "scope": "den",
    "direct_wake_policy": "only_when_no_live_lead",
    "can_solve_alpha_permissions": True,
    "updated_at": "2026-12-30T15:18:00Z",
    "seat_status": "running",
    "unread_inbox_count": 1,
    "live_session_title": "Sara · Den Lead",
    "alpha": {
        "handle": "sara",
        "name": "Sara",
        "gender": "female",
        "traits": ["calm", "decisive", "portfolio-wide"],
        "model": "antigravity-pro",
        "pack_id": "neon",
        "color": "#e8b84b",
        "builtin": False,
    },
}

_DEMO_EXTRA_SESSIONS = [
    {
        "id": _DEN_LEAD_THREAD_ID,
        "source": "harness",
        "run_id": "demo-den-lead",
        "session_id": "demo-den-lead",
        "parent_id": None,
        "role": "alpha",
        "scope": "den",
        "is_den_lead": True,
        "label": "Sara · Den Lead",
        "display_title": "Sara · Den Lead",
        "model": "antigravity-pro",
        "resolved_model": "Gemini 4 Neon (High)",
        "pack_id": "neon",
        "provider_id": "antigravity",
        "effort": "high",
        "cwd": "~/projects",
        "status": "idle",
        "is_warm": True,
        "warm_turns": 9,
        "can_reply": True,
        "can_stop": False,
        "started_at": "2026-12-30T12:00:00Z",
        "updated_at": "2026-12-30T15:18:00Z",
        "status_preview": "Done: morning portfolio rollup ready — 12 local GPU PRs green, 0 blockers.",
        "status_preview_kind": "done",
        "status_preview_updated_at": "2026-12-30T15:18:00Z",
        "stats": {
            "total_tokens": 96400,
            "context_used_tokens": 42100,
            "context_window_tokens": 1000000,
            "context_pct": 4.2,
            "cache_hit_pct": 91.2,
            "est_cost_usd": 0.0,
            "is_local": False,
            "is_subscription": True,
        },
        "usage": {"num_turns": 9},
    },
    {
        "id": _BRIDGE_THREAD_ID,
        "source": "harness",
        "run_id": "demo-bridge-ops",
        "session_id": "demo-bridge-ops",
        "parent_id": _DEN_LEAD_THREAD_ID,
        "role": "alpha",
        "label": "Cross-Project #bridge Sync",
        "display_title": "Cross-Project #bridge Sync",
        "model": "antigravity-pro",
        "resolved_model": "Gemini 4 Neon (High)",
        "pack_id": "neon",
        "provider_id": "antigravity",
        "cwd": "~/projects/acme-api",
        "git_branch": "feat/retry-after-sync",
        "status": "idle",
        "can_reply": True,
        "can_stop": False,
        "started_at": "2026-12-30T14:20:00Z",
        "updated_at": "2026-12-30T15:14:00Z",
        "status_preview": "Action needed: approve #bridge dispatch to Harbor Web (@neon) for Retry-After sync.",
        "status_preview_kind": "action",
        "status_preview_updated_at": "2026-12-30T15:14:00Z",
        "stats": {
            "total_tokens": 58200,
            "context_used_tokens": 26500,
            "context_window_tokens": 1000000,
            "context_pct": 2.7,
            "cache_hit_pct": 89.0,
            "est_cost_usd": 0.0,
            "is_local": False,
            "is_subscription": True,
        },
        "usage": {"num_turns": 4},
    },
]

_HTML_REPORT_CARD = """```html
<style>
  * { box-sizing: border-box; }
  body { margin: 0; font-family: var(--font-sans, system-ui, -apple-system, sans-serif); color: var(--text); background: transparent; }
  .card { background: var(--surface); border: 1px solid var(--border-strong, var(--border)); border-radius: 10px; padding: 13px 16px; }
  .head { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding-bottom: 9px; margin-bottom: 10px; border-bottom: 1px solid var(--border); }
  .kicker { font-family: var(--font-mono, monospace); font-size: 10px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: var(--accent); }
  .title { font-size: 14.5px; font-weight: 700; margin-top: 1px; color: var(--text); }
  .badge { font-family: var(--font-mono, monospace); font-size: 10.5px; font-weight: 600; padding: 3px 9px; border-radius: 999px; background: color-mix(in srgb, var(--ok) 15%, transparent); color: var(--ok); border: 1px solid color-mix(in srgb, var(--ok) 35%, transparent); white-space: nowrap; }
  .kpis { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; margin-bottom: 10px; }
  .kpi { background: var(--bg); border: 1px solid var(--border); border-radius: 7px; padding: 8px 10px; }
  .kpi-lbl { font-size: 10px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); }
  .kpi-val { font-size: 16px; font-weight: 700; margin-top: 1px; color: var(--text); }
  .kpi-val.ok { color: var(--ok); }
  .kpi-val.accent { color: var(--accent); }
  .kpi-sub { font-size: 11px; color: var(--muted); margin-top: 1px; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th { text-align: left; font-size: 10px; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); padding: 4px 8px; border-bottom: 1px solid var(--border); }
  td { padding: 6px 8px; border-bottom: 1px solid var(--border); color: var(--text); }
  tr:last-child td { border-bottom: none; }
  .pill { display: inline-block; font-family: var(--font-mono, monospace); font-size: 10.5px; padding: 2px 7px; border-radius: 5px; font-weight: 600; }
  .pill-ok { background: color-mix(in srgb, var(--ok) 14%, transparent); color: var(--ok); }
  .pill-warn { background: color-mix(in srgb, var(--warn) 16%, transparent); color: var(--warn); }
</style>
<div class="card">
  <div class="head">
    <div>
      <div class="kicker">Portfolio Rollup &middot; Multi-Project Pack</div>
      <div class="title">Morning Sprint Health &amp; Local GPU Verification</div>
    </div>
    <span class="badge">All CI Gates Green</span>
  </div>
  <div class="kpis">
    <div class="kpi">
      <div class="kpi-lbl">PRs Shipped (24h)</div>
      <div class="kpi-val ok">12 Merged</div>
      <div class="kpi-sub">9 built &amp; reviewed on free local GPU</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">Cloud API Spend</div>
      <div class="kpi-val accent">$0.18</div>
      <div class="kpi-sub">94% offloaded to local open-weight Pups</div>
    </div>
    <div class="kpi">
      <div class="kpi-lbl">Human Gates</div>
      <div class="kpi-val">1 Pending</div>
      <div class="kpi-sub">Tier-3 production TTL sign-off ready</div>
    </div>
  </div>
  <table>
    <thead>
      <tr><th>Project Pack</th><th>Lead Alpha</th><th>Active Stream</th><th>Status</th></tr>
    </thead>
    <tbody>
      <tr>
        <td><strong>Acme API</strong></td>
        <td>@wolfe</td>
        <td>Token-bucket limiter + Redis failover (#412)</td>
        <td><span class="pill pill-warn">Awaiting Tier-3</span></td>
      </tr>
      <tr>
        <td><strong>Harbor Web</strong></td>
        <td>@neon</td>
        <td>Retry-After client backoff &amp; checkout QA</td>
        <td><span class="pill pill-ok">Ready via #bridge</span></td>
      </tr>
      <tr>
        <td><strong>Core Harness</strong></td>
        <td>@codex</td>
        <td>Hermetic unit suite + read-only diff checks</td>
        <td><span class="pill pill-ok">18/18 Passing</span></td>
      </tr>
    </tbody>
  </table>
</div>
```"""

_ACTION_CARD_BLOCK = """```action-card
{
  "id": "demo-tier3-redis-ttl",
  "title": "Approve production Redis failover TTL cutover (60s -> 30s)?",
  "summary": "All 18 rate-limiter unit tests and read-only diff checks passed. Changing production cache TTL is a Tier-3 action locked strictly to Human approval.",
  "category": "confirm",
  "context_pills": [
    {"label": "Project", "value": "acme-api"},
    {"label": "Gate", "value": "Tier-3 Human Only"},
    {"label": "PR", "value": "#412"}
  ],
  "metrics": {
    "Unit Tests": "18/18 green",
    "p95 Latency": "-14ms est.",
    "Rollback": "1-click revert"
  },
  "recommended_option_id": "canary",
  "rationale": "Start with a 10% canary to verify 30s failover under live traffic before expanding to 100%, with instant automatic rollback.",
  "options": [
    {
      "id": "canary",
      "label": "Roll out to 10% canary first",
      "description": "Applies 30s TTL to canary nodes, monitors p95 & error budget for 15 minutes.",
      "style": "primary",
      "reply_text": "Approved: roll out the 30s Redis TTL to 10% canary first and report vitals."
    },
    {
      "id": "full",
      "label": "Apply to 100% production now",
      "description": "Cuts over all API workers immediately and watches error-rate alerts.",
      "style": "secondary",
      "reply_text": "Approved: apply 30s Redis TTL to 100% production and monitor."
    },
    {
      "id": "hold",
      "label": "Hold until next maintenance window",
      "style": "ghost",
      "reply_text": "Hold the TTL change until our scheduled maintenance window."
    }
  ],
  "multi_select": false,
  "follow_up_note": true,
  "follow_up_placeholder": "Add rollout instructions or monitoring thresholds..."
}
```"""

_DISPATCH_CARD_BLOCK = """```dispatch-card
{
  "target_project": "harbor-web",
  "target_alpha": "@neon",
  "work_size": "feature",
  "title": "Align Retry-After client jitter with acme-api rate limiter",
  "summary": "Update Harbor Web retry backoff to honor server Retry-After headers and run cross-browser checkout regression checks before PR #412 merges.",
  "bead_count": 3,
  "est_pups": 2,
  "recommended_action": "dispatch",
  "rationale": "2 free local GPU Pup slots available and 82% weekly cloud quota remaining; @neon is online and ready to claim.",
  "payload": {
    "kind": "handoff",
    "priority": "high",
    "refs": ["PR#412", "ac-100.2", "hw-200.1"],
    "target_pack_id": "pack_neon"
  }
}
```"""

_DEN_LEAD_ITEMS = [
    {
        "kind": "user",
        "timestamp": "2026-12-30T15:15:00Z",
        "text": "Give me a morning rollup across all active packs — how are local GPU runs holding up and is anything waiting on me?",
    },
    {
        "kind": "tool_use",
        "id": "tu-dl-1",
        "name": "fleet_snapshot",
        "input": {"scope": "all_projects", "include_ci": True},
        "timestamp": "2026-12-30T15:15:04Z",
    },
    {
        "kind": "tool_result",
        "tool_use_id": "tu-dl-1",
        "text": "3 active packs healthy · 12 PRs merged (9 local GPU, 0 failures) · 1 Tier-3 approval waiting",
        "is_error": False,
        "timestamp": "2026-12-30T15:15:06Z",
    },
    {
        "kind": "assistant",
        "timestamp": "2026-12-30T15:18:00Z",
        "text": (
            "**All three project packs are green — 12 PRs merged in the last 24 hours with 94% of execution offloaded to your local GPU.**\n\n"
            + _HTML_REPORT_CARD
        ),
    },
]

_CARDS_ITEMS = [
    {
        "kind": "user",
        "timestamp": "2026-12-30T15:05:00Z",
        "text": "Are the rate-limiter tests and review clean? Ready to tighten the production failover TTL?",
    },
    {
        "kind": "assistant",
        "timestamp": "2026-12-30T15:06:00Z",
        "text": (
            "All `18/18` limiter tests and the read-only diff review passed cleanly. "
            "Production Redis TTL is **Tier-3 human-gated** — pick how you want to roll it out:\n\n"
            + _ACTION_CARD_BLOCK
        ),
    },
]

_BRIDGE_ITEMS = [
    {
        "kind": "user",
        "timestamp": "2026-12-30T15:11:00Z",
        "text": "Bridge the new Retry-After contract over to Harbor Web so @neon's team aligns client backoff before we merge PR #412.",
    },
    {
        "kind": "assistant",
        "timestamp": "2026-12-30T15:14:00Z",
        "text": (
            "Prepared a cross-project **`#bridge` handoff** from **Acme API (`@wolfe`)** to **Harbor Web (`@neon`)** "
            "with live Den capacity checked. Click **Dispatch Now** to wake `@neon` immediately, or **Queue to Inbox** for async pickup:\n\n"
            + _DISPATCH_CARD_BLOCK
        ),
    },
]


def _demo_fleet_snapshot() -> dict:
    return {
        "ok": True,
        "generated_at": "2026-12-30T15:14:00Z",
        "local_engine": {"active": "basalt", "status": "healthy", "online": True, "model": "Qwen4-35B-A3B"},
        "seats": {
            "active": 3,
            "cap": 10,
            "max": 10,
            "active_betas": 1,
            "betas_active": 1,
            "betas_cap": 2,
        },
        "workers": {
            "basalt_online": True,
            "basalt_active": 1,
            "basalt_pups": 1,
            "basalt_cap": 4,
            "basalt_builders": 1,
            "basalt_builders_cap": 2,
            "basalt_reviewers": 0,
            "basalt_reviewers_cap": 2,
        },
        "quota": {
            "used_pct": 18.0,
            "pct_used": 18.0,
            "pct_remaining": 82.0,
            "headroom_label": "82% free",
            "pace_status": "healthy",
            "status": "healthy",
            "days_to_100": 9.4,
            "days_to_reset": 4.2,
        },
        "pace": {"status": "healthy", "burn_rate_usd_hr": 0.12, "days_to_100": 9.4, "days_to_reset": 4.2},
        "backlog": {"ready": 4, "in_progress": 3, "blocked": 1},
        "projects": [
            {
                "id": "proj_demo_acme",
                "slug": "acme-api",
                "name": "Acme API",
                "lead_alpha_handle": "wolfe",
                "lead_alpha_status": "running",
                "lead_status": "running",
                "seat_status": "running",
            },
            {
                "id": "proj_demo_harbor",
                "slug": "harbor-web",
                "name": "Harbor Web",
                "lead_alpha_handle": "neon",
                "lead_alpha_status": "idle",
                "lead_status": "idle",
                "seat_status": "idle",
            },
        ],
        "mini_summary": {
            "seats": "3/10",
            "betas": "1/2",
            "basalt": "1/4",
            "quota": "82% free",
        },
        "policy": {
            "basalt_pup_cap": 4,
            "max_basalt_builders": 2,
            "max_basalt_reviewers": 2,
            "max_total_active_agents": 10,
            "target_beta_cap": 2,
        },
        "warnings": [],
        "lan_compute_nodes": [],
    }


def _demo_fleet_quote() -> dict:
    return {
        "ok": True,
        "schema_version": "fleet_quote.v1",
        "quote_id": "q_demo_bridge_01",
        "recommended_action": "dispatch",
        "recommended_action_label": "Dispatch Now",
        "projected_quota_delta_pct": 1.2,
        "projected_cost_usd": 0.0,
        "projected_eta_hours": 0.4,
        "rationale": "2 free local GPU slots and 82% weekly cloud headroom; @neon is ready to claim.",
        "worker_split": {
            "local_basalt": 2,
            "cloud_spillover": 0,
            "review_model": "local-basalt",
            "summary": "2 local GPU Pups · $0 review",
        },
        "estimate": {
            "display_label": "+1.2% plan quota · $0 local GPU · ~24m",
            "worker_summary": "2 local GPU Pups · $0 review",
            "plan_quota_delta_pct": 1.2,
            "api_cash_usd": 0.0,
            "review_cash_usd_est": 0.0,
            "review_cash_max_usd": 0.0,
            "total_cash_usd_est": 0.0,
            "total_cash_max_usd": 0.0,
            "review_model": "local-basalt",
            "eta_hours": 0.4,
        },
    }


def _demo_beads_for_project(project_id: str) -> dict:
    """100% synthetic public-safe Beads distinct per demo project."""
    by_project = {
        "proj_demo_acme": [
            {
                "id": "ac-100",
                "title": "Initiative: Acme API Rate Limiter & Failover",
                "status": "in_progress",
                "priority": 0,
                "issue_type": "epic",
                "labels": ["initiative", "backend", "acme-api"],
                "project_id": "proj_demo_acme",
                "project_name": "Acme API",
                "updated_at": "2026-12-30T15:12:00Z",
                "created_at": "2026-12-28T18:00:00Z",
            },
            {
                "id": "ac-100.1",
                "parent": "ac-100",
                "title": "Atomic Lua sliding-bucket limiter core (limiter.py)",
                "status": "closed",
                "priority": 1,
                "issue_type": "task",
                "labels": ["backend", "redis", "local-basalt"],
                "project_id": "proj_demo_acme",
                "project_name": "Acme API",
                "updated_at": "2026-12-30T14:20:00Z",
                "created_at": "2026-12-28T18:30:00Z",
                "links": {"pr": "#410"},
            },
            {
                "id": "ac-100.2",
                "parent": "ac-100",
                "title": "Wire burst-limit middleware & /healthz exemption",
                "status": "in_progress",
                "priority": 1,
                "issue_type": "task",
                "labels": ["backend", "api"],
                "project_id": "proj_demo_acme",
                "project_name": "Acme API",
                "updated_at": "2026-12-30T15:10:00Z",
                "created_at": "2026-12-29T09:15:00Z",
                "links": {"pr": "#412"},
            },
            {
                "id": "ac-100.3",
                "parent": "ac-100",
                "title": "Parameterized Redis outage chaos & failover matrix",
                "status": "open",
                "priority": 1,
                "issue_type": "task",
                "labels": ["tests", "local-basalt"],
                "project_id": "proj_demo_acme",
                "project_name": "Acme API",
                "updated_at": "2026-12-30T13:55:00Z",
                "created_at": "2026-12-29T16:40:00Z",
            },
            {
                "id": "ac-100.4",
                "parent": "ac-100",
                "title": "Production Redis TTL cutover (60s -> 30s) & rollback gate",
                "status": "blocked",
                "priority": 1,
                "issue_type": "task",
                "labels": ["human-approval", "ops"],
                "project_id": "proj_demo_acme",
                "project_name": "Acme API",
                "updated_at": "2026-12-30T14:50:00Z",
                "created_at": "2026-12-30T10:00:00Z",
            },
        ],
        "proj_demo_harbor": [
            {
                "id": "hw-200",
                "title": "Initiative: Harbor Web Retry Backoff & Checkout Polish",
                "status": "in_progress",
                "priority": 1,
                "issue_type": "epic",
                "labels": ["initiative", "frontend"],
                "project_id": "proj_demo_harbor",
                "project_name": "Harbor Web",
                "updated_at": "2026-12-30T14:40:00Z",
                "created_at": "2026-12-29T10:00:00Z",
            },
            {
                "id": "hw-200.1",
                "parent": "hw-200",
                "title": "Align frontend exponential retry jitter with Retry-After header",
                "status": "in_progress",
                "priority": 1,
                "issue_type": "task",
                "labels": ["frontend", "reliability"],
                "project_id": "proj_demo_harbor",
                "project_name": "Harbor Web",
                "updated_at": "2026-12-30T14:35:00Z",
                "created_at": "2026-12-29T11:20:00Z",
            },
            {
                "id": "hw-200.2",
                "parent": "hw-200",
                "title": "Cross-browser visual regression & keyboard accessibility sweep",
                "status": "open",
                "priority": 2,
                "issue_type": "task",
                "labels": ["ui", "playwright"],
                "project_id": "proj_demo_harbor",
                "project_name": "Harbor Web",
                "updated_at": "2026-12-30T12:15:00Z",
                "created_at": "2026-12-29T15:00:00Z",
            },
        ],
    }
    if project_id in by_project:
        beads = by_project[project_id]
    elif not project_id:
        beads = by_project["proj_demo_acme"] + by_project["proj_demo_harbor"]
    else:
        beads = []
    return {
        "ok": True,
        "available": True,
        "beads": beads,
        "issues": beads,
        "counts": {
            "total": len(beads),
            "open": sum(1 for b in beads if b["status"] == "open"),
            "in_progress": sum(1 for b in beads if b["status"] == "in_progress"),
            "blocked": sum(1 for b in beads if b["status"] == "blocked"),
            "closed": sum(1 for b in beads if b["status"] == "closed"),
        },
    }


def _install_demo_routes(page, base_url: str) -> None:
    """Keep static demo captures clean, active, and richly populated with zero live data."""
    # Fetch real demo baselines once from the ephemeral demo server so we stay in sync
    base_config = json.loads(urllib.request.urlopen(f"{base_url}/api/config", timeout=5).read())
    base_sessions = json.loads(urllib.request.urlopen(f"{base_url}/api/sessions", timeout=5).read())

    patched_config = copy.deepcopy(base_config)
    patched_config["den_lead"] = copy.deepcopy(_DEMO_DEN_LEAD_OBJ)
    patched_config["pinned_ids"] = ["claude:demo-wolfe-main"]
    patched_config["auto_decide_cards"] = False

    all_sessions = copy.deepcopy(_DEMO_EXTRA_SESSIONS) + copy.deepcopy(base_sessions.get("sessions", []))
    session_by_id = {s["id"]: s for s in all_sessions}

    demo_queue_bridge = json.dumps(
        {
            "ok": True,
            "thread_id": _BRIDGE_THREAD_ID,
            "composer": [
                {
                    "id": "q_demo_01",
                    "text": "Run the full Redis failover regression suite once @neon confirms Retry-After alignment",
                    "sender": "human",
                    "priority": "normal",
                    "status": "deferred",
                    "delivery_mode": "send_later",
                    "delivery_state": "held_send_later",
                    "delivery_label": "Held (Send Later)",
                    "created_at": "2026-12-30T15:14:30Z",
                }
            ],
            "callbacks": [],
            "items": [],
        }
    )
    demo_queue_empty = json.dumps(
        {"ok": True, "composer": [], "callbacks": [], "items": []}
    )

    def handle_config(route) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(patched_config),
        )

    def handle_den_lead(route) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"ok": True, "den_lead": _DEMO_DEN_LEAD_OBJ}),
        )

    def handle_sessions(route) -> None:
        url_path = urllib.parse.urlparse(route.request.url).path
        if url_path == "/api/sessions":
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"sessions": all_sessions}),
            )
            return
        if url_path.endswith("/queue"):
            body = demo_queue_bridge if urllib.parse.quote(_BRIDGE_THREAD_ID, safe="") in url_path or _BRIDGE_THREAD_ID in url_path else demo_queue_empty
            route.fulfill(status=200, content_type="application/json", body=body)
            return
        parts = [p for p in url_path.split("/") if p]
        if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
            sid = urllib.parse.unquote(parts[2])
            if sid == _DEN_LEAD_THREAD_ID:
                items = _DEN_LEAD_ITEMS
            elif sid == _CARDS_THREAD_ID:
                items = _CARDS_ITEMS
            elif sid == _BRIDGE_THREAD_ID:
                items = _BRIDGE_ITEMS
            else:
                route.continue_()
                return
            meta = session_by_id.get(sid, all_sessions[0])
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"meta": meta, "items": items, "total": len(items)}),
            )
            return
        route.continue_()

    def handle_beads(route) -> None:
        parsed = urllib.parse.urlparse(route.request.url)
        qs = urllib.parse.parse_qs(parsed.query)
        pid = (qs.get("project_id") or [""])[0]
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_demo_beads_for_project(pid)),
        )

    def handle_fleet(route) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_demo_fleet_snapshot()),
        )

    def handle_fleet_quote(route) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(_demo_fleet_quote()),
        )

    def handle_onboarding(route) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "ok": True,
                    "onboarding": {
                        "status": "completed",
                        "dismissed": True,
                        "profile": "returning",
                        "completed_at": "2026-12-30T12:00:00Z",
                    },
                    "profile": "returning",
                }
            ),
        )

    page.route("**/api/config", handle_config)
    page.route("**/api/den-lead", handle_den_lead)
    page.route("**/api/onboarding*", handle_onboarding)
    page.route("**/api/sessions**", handle_sessions)
    page.route("**/api/beads*", handle_beads)
    page.route("**/api/fleet/snapshot*", handle_fleet)
    page.route("**/api/fleet/quote*", handle_fleet_quote)


def _set_theme(page, theme: str) -> None:
    page.evaluate(
        """(t) => {
          localStorage.setItem('wolfeden_theme', t);
          localStorage.setItem('wolfeden_color_theme', 'default');
          localStorage.setItem('wolfeden_onboarding_dismissed', '1');
          document.documentElement.setAttribute('data-theme', t);
          document.documentElement.removeAttribute('data-color-theme');
          if (window.WolfeDenThemes && typeof window.WolfeDenThemes.applyColorTheme === 'function') {
            window.WolfeDenThemes.applyColorTheme('default');
          }
          if (typeof applyTheme === 'function') applyTheme(t);
        }""",
        theme,
    )
    page.wait_for_timeout(400)


def _stabilize(page, extra_ms: int = 600) -> None:
    page.evaluate(
        """() => {
          if (window.WolfeDenWave1 && typeof window.WolfeDenWave1.runSyncPass === 'function') window.WolfeDenWave1.runSyncPass();
          if (window.WolfeDenWave2 && typeof window.WolfeDenWave2.runSyncPass === 'function') window.WolfeDenWave2.runSyncPass();
          if (window.WolfeDenWave3 && typeof window.WolfeDenWave3.runSyncPass === 'function') window.WolfeDenWave3.runSyncPass();
          // Calm any SSE "Reconnecting..." / "Reconnecting…" pill cleanly to "Live"
          const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
          const hits = [];
          let n;
          while ((n = walker.nextNode())) {
            if (/^\\s*[•·]?\\s*Reconnecting(?:\\.{1,3}|\\u2026)?\\s*$/i.test(n.nodeValue || '')) hits.push(n);
          }
          for (const node of hits) {
            node.nodeValue = 'Live';
            const pill = node.parentElement;
            if (pill) {
              pill.style.color = 'var(--ok, #4ade80)';
              pill.style.borderColor = 'color-mix(in srgb, var(--ok, #4ade80) 35%, transparent)';
              const dot = pill.querySelector('.dot, .sse-dot') || (pill.previousElementSibling && pill.previousElementSibling.classList.contains('dot') ? pill.previousElementSibling : null);
              if (dot) dot.style.background = 'var(--ok, #4ade80)';
            }
          }
          // Dismiss any lingering onboarding overlay/pill just in case
          for (const sel of ['#onboardingWizardModal', '#onboardingResumePill']) {
            const el = document.querySelector(sel);
            if (el) el.remove();
          }
          // Ensure showcased card is scrolled cleanly into view with zero bottom clipping
          const targetCard = document.querySelector('.html-report-card, .action-card, .dispatch-card');
          if (targetCard) {
            targetCard.scrollIntoView({ behavior: 'instant', block: 'end' });
          }
          for (const scroller of document.querySelectorAll('#messages, #chatStream, .messages, .chat-scroll, .thread-messages, main .thread-body')) {
            if (scroller.scrollHeight > scroller.clientHeight + 20) {
              scroller.scrollTop = scroller.scrollHeight;
            }
          }
        }"""
    )
    page.wait_for_timeout(extra_ms)


def _open_thread(page, base_url: str, theme: str, thread_label_substring: str, *, wait_selector: str = "") -> None:
    page.goto(base_url, wait_until="domcontentloaded", timeout=25000)
    page.wait_for_selector("#sessionList .session-item, #denLeadCard .session-item", timeout=15000)
    _set_theme(page, theme)
    page.wait_for_timeout(400)
    clicked = page.evaluate(
        """(needle) => {
          const items = Array.from(document.querySelectorAll('#denLeadCard .session-item, #sessionList .session-item'));
          const hit = items.find(el => (el.textContent || '').includes(needle));
          if (hit) { hit.click(); return true; }
          if (items[0]) { items[0].click(); return false; }
          return false;
        }""",
        thread_label_substring,
    )
    if not clicked:
        print(f"WARN: thread matching {thread_label_substring!r} not found by label; fell back to first item")
    if wait_selector:
        try:
            page.wait_for_selector(wait_selector, timeout=8000)
        except Exception:
            pass
    page.wait_for_timeout(1200)
    _stabilize(page, 650)


def _open_command_section(page, base_url: str, theme: str, route_hash: str, label_text: str) -> None:
    page.goto(f"{base_url}/{route_hash}", wait_until="domcontentloaded", timeout=25000)
    page.wait_for_selector("#sessionList", state="attached", timeout=15000)
    _set_theme(page, theme)
    page.wait_for_timeout(500)
    page.evaluate(
        """(lbl) => {
          const btns = Array.from(document.querySelectorAll('aside button, .sidebar button, .command-nav button, [data-cmd-tab], [data-command-tab], .cmd-item, .nav-item'));
          const match = btns.find(b => {
            const t = (b.textContent || '').trim();
            return t.startsWith(lbl) || t.includes(lbl + '\\n') || t === lbl;
          });
          if (match) match.click();
        }""",
        label_text,
    )
    page.wait_for_timeout(900)
    _stabilize(page, 500)


def capture_all() -> list[tuple[str, int]]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env["WOLFE_DISABLE_READY_QUEUE_WATCHER"] = "1"
    env["WOLFE_DISABLE_BOOT_SWEEP"] = "1"
    env["PYTHONUTF8"] = "1"

    with tempfile.TemporaryDirectory(prefix="wolfeden-shots-", ignore_cleanup_errors=True) as tmpdir:
        proc = subprocess.Popen(
            [sys.executable, str(SERVER_PY), "--demo-data", "--host", "127.0.0.1", "--port", str(port)],
            cwd=tmpdir,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        results: list[tuple[str, int]] = []
        try:
            _wait_health(base_url)
            # Warm the demo usage cache once so Usage screenshots never catch SWR skeleton
            try:
                urllib.request.urlopen(f"{base_url}/api/usage?window=7d", timeout=5).read()
            except Exception:
                pass
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    for theme in ("dark", "light"):
                        init_js = f"""
                        localStorage.setItem('wolfeden_theme', '{theme}');
                        localStorage.setItem('wolfeden_color_theme', 'default');
                        localStorage.setItem('wolfeden_onboarding_dismissed', '1');
                        """

                        # Desktop 1440x900 (1.5x Retina -> 2160x1350)
                        ctx = browser.new_context(
                            viewport={"width": 1440, "height": 900},
                            device_scale_factor=1.5,
                            color_scheme=theme,
                        )
                        page = ctx.new_page()
                        page.add_init_script(init_js)
                        _install_demo_routes(page, base_url)

                        # 1. Command Post + HTML Executive Report Card (Den Lead Sara)
                        _open_thread(page, base_url, theme, "Sara", wait_selector=".html-report-card iframe")
                        out_chat = OUT_DIR / f"wolfeden-chat-{theme}.jpg"
                        page.screenshot(path=str(out_chat), type="jpeg", quality=86)
                        results.append((out_chat.name, out_chat.stat().st_size))

                        # 2. Interactive Action Cards & Tier-3 Approvals (Wolfe Alpha)
                        _open_thread(page, base_url, theme, "Wolfe", wait_selector=".action-card")
                        out_cards = OUT_DIR / f"wolfeden-cards-{theme}.jpg"
                        page.screenshot(path=str(out_cards), type="jpeg", quality=86)
                        results.append((out_cards.name, out_cards.stat().st_size))

                        # 3. Cross-Project #bridge & Interactive Dispatch Card + Send Later Queue
                        _open_thread(page, base_url, theme, "Cross-Project #bridge", wait_selector=".dispatch-card")
                        out_bridge = OUT_DIR / f"wolfeden-bridge-{theme}.jpg"
                        page.screenshot(path=str(out_bridge), type="jpeg", quality=86)
                        results.append((out_bridge.name, out_bridge.stat().st_size))

                        # 4. Command -> Tasks (Board view)
                        _open_command_section(page, base_url, theme, "#command/tasks", "Tasks")
                        page.evaluate(
                            """() => {
                              const boardBtn = Array.from(document.querySelectorAll('button')).find(b => (b.textContent || '').trim() === 'Board');
                              if (boardBtn) boardBtn.click();
                            }"""
                        )
                        page.wait_for_timeout(600)
                        _stabilize(page, 400)
                        out_tasks = OUT_DIR / f"wolfeden-tasks-{theme}.jpg"
                        page.screenshot(path=str(out_tasks), type="jpeg", quality=86)
                        results.append((out_tasks.name, out_tasks.stat().st_size))

                        # 5. Command -> Usage (wait until SWR skeleton clears)
                        _open_command_section(page, base_url, theme, "#command/usage", "Usage")
                        try:
                            page.wait_for_function(
                                "() => !document.body.innerText.includes('SWR cache warming') && document.body.innerText.includes('85.4%')",
                                timeout=8000,
                            )
                        except Exception:
                            page.wait_for_timeout(1500)
                        _stabilize(page, 450)
                        out_fleet = OUT_DIR / f"wolfeden-fleet-{theme}.jpg"
                        page.screenshot(path=str(out_fleet), type="jpeg", quality=86)
                        results.append((out_fleet.name, out_fleet.stat().st_size))
                        ctx.close()
                finally:
                    browser.close()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        return results


if __name__ == "__main__":
    captured = capture_all()
    for name, size in captured:
        print(f"CAPTURED {name}: {size // 1024} KB")
