#!/usr/bin/env python3
"""WolfeDen server: a warm, stdlib-only local UI for packrun workers and
native Claude Code sessions.

Endpoints:
    GET  /                                   -> packages/wolfeden/index.html
    GET  /api/config                         -> {"default_cwd": "...", "recent_cwds": [...], "auto_update": bool, "update_status": {...}}
    POST /api/config                         -> {"auto_update"?, "default_cwd"?} -> updated config
    POST /api/update                         -> check/apply fast-forward repo update -> {"ok": bool, "update_status": {...}}
    GET  /api/sessions                       -> {"sessions": [...]} newest first
    GET  /api/usage?window=24h|7d|all        -> usage & cost breakdown by model
    GET  /api/sessions/<encoded_id>?after=n  -> {"meta": {...}, "items": [...], "total": n}
    POST /api/sessions/<encoded_id>/reply    -> {"message": "...", "model"?, "effort"?} -> 202
    POST /api/sessions/<encoded_id>/stop     -> stop running process tree -> 200 / 409
    POST /api/runs/launch                    -> {model, cwd, permission_mode, effort?, label, prompt} -> 202

Binds to 127.0.0.1 by default. Never reads .env or credential files.
"""
import argparse
import atexit
import base64
import collections
import copy
import ctypes
import datetime
import errno
import hashlib
import json
import math
import os
import pathlib
import queue
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import providers as _providers  # noqa: E402
import council as _council  # noqa: E402
import projects as _projects  # noqa: E402
import bridge as _bridge  # noqa: E402
import recommender as _recommender  # noqa: E402
import demo_data as _demo_data  # noqa: E402
import antigravity_store as _agy_store  # noqa: E402
import ccr_manager as _ccr_mgr  # noqa: E402
import permissions as _permissions  # noqa: E402
import recall as _recall  # noqa: E402
import memory_store as _memory  # noqa: E402
import skill_curator as _curator  # noqa: E402
import scheduler as _scheduler  # noqa: E402
import checkpoints as _checkpoints  # noqa: E402
import thread_rotation as _thread_rotation  # noqa: E402
import session_ops as _session_ops  # noqa: E402
import pr_monitor as _pr_monitor  # noqa: E402
import bg_tasks as _bg_tasks  # noqa: E402
import beads_store as _beads_store  # noqa: E402
import janitor as _janitor  # noqa: E402
ROOT = HERE.parent.parent
PACKRUN_DIR = ROOT / "packages" / "packrun"
RUNS_DIR = PACKRUN_DIR / "runs"
RUN_WORKER = PACKRUN_DIR / "packrun.ps1"
INDEX_HTML = HERE / "index.html"
GUIDE_HTML = HERE / "guide.html"
ASSETS_DIR = HERE / "assets"
DOCS_ASSETS_DIR = ROOT / "docs" / "assets"
DEMO_MODE = False
PROJECTS_DIR = pathlib.Path.home() / ".claude" / "projects"
WOLFEDEN_CONFIG_PATH = pathlib.Path.home() / ".claude" / "wolfeden.json"
DEFAULT_CWD_OVERRIDE = None
UPDATE_SCRIPT = ROOT / "scripts" / "update.py"
VERSION_FILE = ROOT / "VERSION"
ALLOWED_UPDATE_CHANNELS = ("stable", "beta", "latest")
DEFAULT_UPDATE_CHANNEL = "stable"
AUTO_UPDATE_INTERVAL_SECONDS = 6 * 3600
_UPDATE_LOCK = threading.Lock()
_UPDATE_STATUS = {"state": "idle", "detail": "Not checked yet"}


def _read_app_version():
    try:
        if VERSION_FILE.is_file():
            v = VERSION_FILE.read_text(encoding="utf-8").strip()
            if v:
                return v
    except OSError:
        pass
    return "1.0.0"

ASSET_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}

# Local inline-image endpoint (/api/local-image): strict extension allowlist, a
# 25 MB cap, and a sandboxed CSP for SVG so a hostile image cannot run script.
LOCAL_IMAGE_CONTENT_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".svg": "image/svg+xml",
}
MAX_LOCAL_IMAGE_BYTES = 25 * 1024 * 1024
_LOCAL_IMAGE_SVG_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; sandbox"

# Optional extra run directories passed via --extra-runs-dir (read-only fallback for legacy runs).
EXTRA_RUNS_DIRS = []

ALLOWED_MODELS = (
    "deepseek", "glm", "glm-pro", "local-vllm", "local-basalt",
    "claude-fable", "claude-opus", "claude-sonnet",
    "antigravity-pro", "antigravity-carbon", "antigravity-flash", "antigravity-flash-lite",
    "codex-astra", "codex-gpt", "codex-mini",
)


def _is_valid_run_model(val):
    return isinstance(val, str) and (val.strip() in ALLOWED_MODELS or _providers.is_supported_model_id(val))
ALLOWED_PERMISSION_MODES = ("acceptEdits", "auto", "plan", "manual", "dontAsk", "default")
ALLOWED_EFFORTS = ("", "low", "medium", "high", "xhigh", "max")
ALLOWED_CLAUDE_MODELS = ("", "opus", "sonnet", "fable", "haiku")
DEFAULT_MODEL_DISPLAY_MODE = "claude"
ALLOWED_MODEL_DISPLAY_MODES = ("claude", "codex", "gemini", "actual")
ALLOWED_CLAUDE_TIERS = ("Fable", "Opus", "Sonnet", "Haiku")
DEFAULT_MODEL_ALIASES = {
    "glm-pro": "Opus",
    "deepseek": "Sonnet",
    "glm": "Sonnet",
    "local-vllm": "Haiku",
    "local-basalt": "Haiku",
    "claude-fable": "Fable",
    "claude-opus": "Opus",
    "claude-sonnet": "Sonnet",
    "antigravity-pro": "Fable",
    "antigravity-carbon": "Opus",
    "antigravity-flash": "Sonnet",
    "antigravity-flash-lite": "Haiku",
    "codex-astra": "Fable",
    "codex-gpt": "Opus",
    "codex-mini": "Sonnet",
}
DEFAULT_VISIBLE_THREAD_TAGS = {
    "billing": True,
    "role": True,
    "model": True,
    "effort": True,
    "project": True,
    "pr": True,
    "cost": True,
    "preview": True,
}
ALLOWED_THREAD_TAG_KEYS = ("billing", "role", "model", "effort", "project", "pr", "cost", "preview")
ALLOWED_PREVIEW_KINDS = ("working", "action", "blocked", "done", "idle")
MAX_PREVIEW_LEN = 240
_SERVER_HOST = "127.0.0.1"
_SERVER_PORT = 4100
_ALIAS_MAP_LOCK = threading.Lock()
_ALIAS_TO_CANONICAL = {}


def _clean_visible_thread_tags(raw):
    tags = dict(DEFAULT_VISIBLE_THREAD_TAGS)
    if isinstance(raw, dict):
        for k in ALLOWED_THREAD_TAG_KEYS:
            if k in raw:
                tags[k] = bool(raw[k])
    return tags


ALLOWED_NGROK_OAUTH_PROVIDERS = ("", "google", "github", "microsoft", "gitlab")
_NGROK_DOMAIN_RE = re.compile(r"^[A-Za-z0-9.-]*$")
_NGROK_LOCK = threading.Lock()
_NGROK_PROC = None
_NGROK_PORT = 4100
_NGROK_STATUS = {"state": "stopped", "url": None, "detail": "Off"}
# Module-level paths so tests/_isolation.py can sandbox them away from live ~/.claude.
WOLFEDEN_NGROK_LOG_PATH = pathlib.Path.home() / ".claude" / "wolfeden-ngrok.log"
WOLFEDEN_NGROK_PID_PATH = pathlib.Path.home() / ".claude" / "wolfeden-ngrok.pid"
_NGROK_LOG_MAX_BYTES = 5 * 1024 * 1024
_NGROK_RECENT_LINES = collections.deque(maxlen=30)
_NGROK_GENERATION = 0
_NGROK_BACKOFF_SCHEDULE = (2.0, 5.0, 15.0, 30.0)
_NGROK_MAX_FAST_FAILURES = 5
_NGROK_HEALTHY_RESET_SECONDS = 60.0
_NGROK_PERMANENT_ERROR_MARKERS = (
    "ERR_NGROK_105",
    "ERR_NGROK_108",
    "invalid authtoken",
    "authentication failed",
)

# Maps canonical "claude:..." session id -> PID spawned by WolfeDen.
_ACTIVE_CLAUDE_PROCS = {}
_SHUTDOWN_EVENT = threading.Event()

DEFAULT_WARM_SESSIONS_ENABLED = True
DEFAULT_WARM_IDLE_TTL_MINUTES = 20
DEFAULT_AUTO_COMPACT_ENABLED = True
DEFAULT_AUTO_COMPACT_THRESHOLD_PCT = 75
CREATE_NO_WINDOW = 0x08000000
_HARNESS_MODEL_MAP = {
    "deepseek": "OpenRouter/deepseek/deepseek-v4.1-flash[1m]",
    "glm": "OpenRouter/z-ai/glm-5.3-flash[1m]",
    "glm-pro": "OpenRouter/z-ai/glm-5.4",
    "local-vllm": "vLLM/qwen4-35b-a3b",
    "local-basalt": "basalt/qwen4-35b-a3b",
    "claude-fable": "Anthropic/claude-fable",
    "claude-opus": "Anthropic/claude-opus",
    "claude-sonnet": "Anthropic/claude-sonnet",
    "antigravity-pro": "OpenRouter/google/gemini-4-neon",
    "antigravity-carbon": "OpenRouter/google/gemini-4-carbon",
    "antigravity-flash": "OpenRouter/google/gemini-4-argon",
    "antigravity-flash-lite": "OpenRouter/google/gemini-4-hydrogen",
    "codex-astra": "OpenRouter/openai/gpt-6.2-astra",
    "codex-gpt": "OpenRouter/openai/gpt-6.2-sol",
    "codex-mini": "OpenRouter/openai/gpt-6-luna",
}
_HARNESS_ALLOWED_TOOLS = (
    "Read", "Edit", "Write", "Glob", "Grep",
    "Bash(python -m unittest *)", "Bash(python -m pytest *)", "Bash(pytest *)",
    "Bash(python scripts/check.py *)", "Bash(ruff *)", "Bash(deno task *)",
    "Bash(curl *)", "Bash(git status*)", "Bash(git diff*)",
    "PowerShell(python -m unittest *)", "PowerShell(python -m pytest *)", "PowerShell(pytest *)",
    "PowerShell(python scripts/check.py *)", "PowerShell(ruff *)", "PowerShell(deno task *)",
    "PowerShell(Invoke-RestMethod *)", "PowerShell(git status*)", "PowerShell(git diff*)",
)

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_DIFF_BYTES = 120_000
UPLOADS_DIR = pathlib.Path(tempfile.gettempdir()) / "wolfeden-uploads"

MAX_CLAUDE_SESSIONS = 60
MAX_USAGE_CLAUDE_SESSIONS = 120
CLAUDE_WINDOW_HOURS = 168
RUNNING_RECENT_SECONDS = 15

WOLFEDEN_TASKS_PATH = pathlib.Path.home() / ".claude" / "wolfeden-tasks.json"
WOLFEDEN_OVERAGE_PATH = pathlib.Path.home() / ".claude" / "wolfeden-overage.json"
TASK_STATUSES = ("blocked", "queued", "in_progress", "ready", "done")
TASK_PRIORITIES = ("low", "medium", "high", "urgent")
DONE_ARCHIVE_AFTER_SECONDS = 24 * 3600
_TASKS_LOCK = threading.Lock()
_OVERAGE_LOCK = threading.Lock()

DEFAULT_CLAUDE_DAILY_LIMIT_USD = 40.0
DEFAULT_CLAUDE_WEEKLY_LIMIT_USD = 200.0
DEFAULT_ANTIGRAVITY_WEEKLY_LIMIT_USD = 500.0
DEFAULT_CODEX_WEEKLY_LIMIT_USD = 250.0
_SESSION_NAME_MAP = {}
SPEND_WARNING_THRESHOLD_PCT = 95.0
RATE_LIMIT_RECENT_SECONDS = 2 * 3600
DEFAULT_OVERLOAD_GUARD_ENABLED = True
DEFAULT_OVERLOAD_MAX_RUNNING = 6
DEFAULT_OVERLOAD_MAX_WIP_TASKS = 6
DEFAULT_OVERLOAD_MAX_QUEUED_TASKS = 10
DEFAULT_OVERLOAD_BURST_10M = 4
DEFAULT_OVERLOAD_BURN_RATE_USD_HR = 8.0
STALE_WIP_TASK_SECONDS = 2 * 3600
_RECENT_LAUNCH_LOCK = threading.Lock()
_RECENT_LAUNCH_TS = []


def _record_launch_event(now_epoch=None):
    """Record a task/agent launch timestamp for 10-minute burst detection."""
    now = time.time() if now_epoch is None else float(now_epoch)
    cutoff = now - 600.0
    with _RECENT_LAUNCH_LOCK:
        _RECENT_LAUNCH_TS[:] = [ts for ts in _RECENT_LAUNCH_TS if ts >= cutoff]
        _RECENT_LAUNCH_TS.append(now)
    _invalidate_sessions_cache()
_RATE_LIMIT_RE = re.compile(
    r"(?:usage\s+limit|rate\s+limit\s+reached|hit\s+your\s+(?:daily|weekly|5-hour|usage)?\s*limit|weekly\s+limit\s+reached|5-hour\s+limit)",
    re.I,
)
_MAINTENANCE_NOTICE = (
    "[MAINTENANCE MODE — INCIDENT-WATCH ONLY: Pause all feature/task work and only run incident-watch.]"
)
# Deliberately contains no "@" character: mention routing must never trigger on this notice.
_ALPHA_STANDING_RULE_NOTICE = (
    "[ALPHA STANDING RULE — DELEGATE, DON'T BUILD DIRECTLY]\n"
    "You are an Alpha strategist. Coordinate, design, review, and verify; never build multi-file features or full subsystems directly when pack capacity is open.\n"
    "- Check idle Betas first (GET http://127.0.0.1:4100/api/sessions): reuse an idle named Beta across worktrees via POST http://127.0.0.1:4100/api/sessions/<url-encoded-id>/clear with {\"cwd\": \"<worktree-path>\"} (fresh 0%-context shift, auto-archiving the old shift) or assign via POST http://127.0.0.1:4100/api/sessions/<url-encoded-id>/reply; archive any temporary worktree Betas immediately on merge.\n"
    "- Full authority to spawn additional Betas (POST http://127.0.0.1:4100/api/runs/launch with tier='beta' and parent_id set to your thread id) whenever parallel streams or workload splitting helps — no need to ask first — while staying within the configured concurrency/burn limit.\n"
    "- Delegate bounded implementation, tests, and exploration to Pups via howl run / delegate-worker (or let Betas staff their own Pups).\n"
    "- Direct-Alpha edits are limited to 1-2 line fixes, tiny doc/rule/memory tweaks, emergency unblock after a Beta/Pup fails twice, or starting queued unblocked work yourself while the pack is at/near its concurrency limit until active slots free up.\n"
    "- In Low-Spend Mode, Betas stay parked per spend-guard and Alpha still delegates building, testing, and exploration to Pups (deepseek / glm / local-vllm via howl run).\n"
    "- Never block your turn with schedule() timers, polling loops, or sleep loops waiting on a Beta. Dispatch or wake the Beta and end your turn immediately so the human can keep chatting with you; server-side auto-wake (notify_parent_on_done, ON by default) automatically wakes you when the Beta finishes, errors, or blocks.\n"
    "- Respect Pack Concurrency & Burn Limits (Queue + Drain): track active Betas and Pups via GET http://127.0.0.1:4100/api/sessions against configured AGENT_LIMIT and burn-guard thresholds; do not keep spawning far over the limit. When at/near the limit and new asks arrive, queue them clearly, begin working on them yourself (scoping, design, prep, or direct implementation of unblocked work), and delegate queued items to Betas/Pups as active slots free up."
)


def _prepend_alpha_standing_rule(prompt, tier):
    """Prefix the Alpha delegation rule for Alpha/Den-Lead launches only, at most once."""
    text = "" if prompt is None else str(prompt)
    if str(tier or "").strip().lower() not in ("alpha", "den_lead"):
        return text
    if _ALPHA_STANDING_RULE_NOTICE in text:
        return text
    if not text:
        return _ALPHA_STANDING_RULE_NOTICE
    return _ALPHA_STANDING_RULE_NOTICE + "\n\n" + text


def _build_project_seat_preamble(proj, alpha_obj):
    """Frame the Project Lead Alpha Seat for one project-scoped Alpha thread.

    Deliberately contains no "@" character: mention routing must never trigger on
    this preamble.
    """
    proj = proj if isinstance(proj, dict) else {}
    alpha_obj = alpha_obj if isinstance(alpha_obj, dict) else {}
    handle = str(alpha_obj.get("handle") or proj.get("lead_alpha_handle") or "").strip().lstrip("@").lower()
    name = str(alpha_obj.get("name") or handle or "Alpha").strip()
    lines = ["[Project Lead Alpha Seat]"]
    lines.append("Alpha persona: %s (handle: %s)" % (name, handle or "unassigned"))
    gender = str(alpha_obj.get("gender") or "").strip()
    if gender:
        lines.append("Gender/pronouns: %s" % gender)
    traits = alpha_obj.get("traits") or []
    if isinstance(traits, str):
        traits = [t.strip() for t in traits.split(",") if t.strip()]
    if isinstance(traits, (list, tuple)) and traits:
        lines.append("Traits: %s" % ", ".join(str(t) for t in traits))
    persona_prompt = str(alpha_obj.get("persona_prompt") or "").strip()
    if persona_prompt:
        lines.append("Persona prompt: %s" % persona_prompt)
    lines.append("Project: %s (id: %s, slug: %s)" % (
        str(proj.get("name") or ""),
        str(proj.get("id") or ""),
        str(proj.get("slug") or ""),
    ))
    lines.append("Project root cwd: %s" % str(proj.get("root_cwd") or proj.get("cwd") or ""))
    lines.append("Isolation mode: %s" % str(proj.get("isolation_mode") or "write_fenced"))
    lines.append("Model stack id: %s" % str(proj.get("model_stack_id") or "claude"))
    repo_slug = str(proj.get("repo_slug") or "").strip()
    if repo_slug:
        lines.append("Repo slug: %s" % repo_slug)
    check_cmd = str(proj.get("check_cmd") or "").strip()
    if check_cmd:
        lines.append("Check command: %s" % check_cmd)
    lines.append(
        "This seat is scoped strictly to this project: coordinate only this project's threads, "
        "Pups and memory, and never leak memory, threads or context across projects."
    )
    return "\n".join(lines).replace("@", "(at)")


def _resolve_project_alpha_model(proj, alpha_obj, requested_model=None, *, pack=None):
    """Pick the Alpha-slot model for a project seat launch."""
    requested = "" if requested_model is None else str(requested_model).strip()
    if requested and _is_valid_run_model(requested):
        return requested
    proj = proj if isinstance(proj, dict) else {}
    alpha_obj = alpha_obj if isinstance(alpha_obj, dict) else {}
    pack = pack if isinstance(pack, dict) else {}
    stack_id = str(pack.get("model_stack_id") or proj.get("model_stack_id") or "claude").strip() or "claude"
    try:
        profiles = _providers.load_profiles_state().get("profiles") or []
    except Exception:
        profiles = []
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        if str(profile.get("id") or "").strip() != stack_id:
            continue
        slot_model = (profile.get("slots") or {}).get("alpha")
        if _is_valid_run_model(slot_model):
            return str(slot_model).strip()
        break
    fallback = alpha_obj.get("model")
    if _is_valid_run_model(fallback):
        return str(fallback).strip()
    return "claude-opus"


_DEAD_SEAT_STATUSES = ("stopped", "failed", "error", "killed", "cancelled", "canceled")


def _find_live_project_lead_seat(proj, *, pack_id=None):
    """Return the project's live, replyable Lead Alpha Seat session, or ``None``.

    The ``thread_projects`` map is consulted so two seats of the same persona in
    different projects (e.g. ``Sara@AcmeApp`` vs ``Sara@WolfePack``) never cross.
    Archived seats (session flag or the persisted ``archived_ids`` config list)
    are never reused; Bridge Dispatch boots a fresh seat instead. When ``pack_id``
    is given the seat is resolved for that Pack only (per-Pack Den Lead
    sovereignty); without it the project's resolved/primary Pack decides.
    """
    proj = proj if isinstance(proj, dict) else {}
    if pack_id:
        target_pack = _projects.get_project_pack(proj, pack_id)
    elif isinstance(proj.get("resolved_pack"), dict):
        target_pack = proj["resolved_pack"]
    else:
        target_pack = _projects.get_primary_pack(proj)
    existing_tid = str((target_pack or {}).get("lead_thread_id") or ("" if pack_id else proj.get("lead_thread_id")) or "").strip()
    if not existing_tid:
        return None
    try:
        tp_map = (_projects.load_projects_state() or {}).get("thread_projects") or {}
    except (OSError, ValueError, LookupError):
        tp_map = {}
    try:
        archived_ids = set(_clean_archived_ids(_read_wolfeden_config().get("archived_ids")))
    except (OSError, ValueError):
        archived_ids = set()
    for s in _list_sessions():
        sid = str(s.get("id") or "").strip()
        aliases = [str(a).strip() for a in (s.get("alias_ids") or ()) if a]
        if sid != existing_tid and existing_tid not in aliases:
            continue
        if s.get("archived") or sid in archived_ids or any(a in archived_ids for a in aliases):
            continue
        if str(s.get("status") or "").lower() in _DEAD_SEAT_STATUSES:
            continue
        mapped_pid = tp_map.get(sid)
        if mapped_pid and mapped_pid != proj.get("id"):
            continue
        if str(s.get("source") or "").lower() == "antigravity" or sid.startswith("antigravity:"):
            continue
        cwd = str(s.get("cwd") or "").strip()
        if cwd and not pathlib.Path(cwd).is_dir():
            continue
        # ``claude:...`` ids are always Claude Code seats even when the session
        # dict omits ``source``; their ``session_id`` must look like a real id.
        is_claude = (
            str(s.get("source") or "").lower() == "claude"
            or sid.startswith("claude:")
        )
        if is_claude and not _ID_RE.match(str(s.get("session_id") or "")):
            continue
        return s
    return None


def _boot_project_lead_seat(proj, *, prompt_text="", payload=None, pack_id=None):
    """Launch a fresh Lead Alpha Seat for ``proj``; return ``(status, body)``."""
    proj = proj if isinstance(proj, dict) else {}
    payload = payload if isinstance(payload, dict) else {}
    eff_pack_id = pack_id or payload.get("pack_id") or proj.get("resolved_pack_id")
    target_pack = _projects.get_project_pack(proj, eff_pack_id) if eff_pack_id else _projects.get_primary_pack(proj)
    handle = str(
        payload.get("lead_alpha_handle")
        or (target_pack or {}).get("lead_alpha_handle")
        or proj.get("lead_alpha_handle")
        or ""
    ).strip().lstrip("@").lower()
    if not handle:
        return 400, {"error": "project has no lead_alpha_handle configured"}
    alpha_obj = _council.find_alpha(handle)
    if alpha_obj is None:
        return 404, {"error": "alpha persona not found: %s" % handle}
    cwd = str(proj.get("root_cwd") or proj.get("cwd") or "").strip()
    if not cwd or not pathlib.Path(cwd).is_dir():
        return 400, {"error": "project root_cwd does not exist"}
    model = _resolve_project_alpha_model(proj, alpha_obj, requested_model=payload.get("model"), pack=target_pack)
    mode = str(payload.get("permission_mode") or "acceptEdits").strip()
    effort = str(payload.get("effort") or "").strip()
    label = str(payload.get("label") or "").strip() or ("%s · %s" % (alpha_obj.get("name") or handle, proj.get("name") or ""))
    default_prompt = "Reporting in as Lead Alpha seat for project %s. Ready to coordinate." % (proj.get("name") or "")
    seat_preamble = _build_project_seat_preamble(proj, alpha_obj)
    launch_payload = {
        "model": model,
        "cwd": cwd,
        "permission_mode": mode,
        "effort": effort,
        "label": label,
        "prompt": seat_preamble + "\n\n" + (str(prompt_text or "").strip() or default_prompt),
        "tier": "alpha",
        "project_id": proj["id"],
        "force_api": bool(payload.get("force_api", False)),
        "confirm_api_fallback": bool(payload.get("confirm_api_fallback", False)),
    }
    status, resp = _execute_launch(launch_payload, skip_alpha_upsert=True)
    if status != 202:
        return status, resp
    try:
        updated_proj, _st = _projects.set_project_lead_seat(
            proj["id"],
            lead_alpha_handle=alpha_obj["handle"],
            lead_thread_id=resp["id"],
            pack_id=(target_pack or {}).get("id"),
        )
    except (ValueError, LookupError) as exc:
        return 500, {"error": "could not record lead seat: %s" % exc}
    return 202, {
        **resp,
        "reused": False,
        "thread_id": resp["id"],
        "project": updated_proj,
        "alpha": alpha_obj,
        "model": resp.get("model") or model,
        "pack_id": (target_pack or {}).get("id"),
    }


def _build_den_lead_seat_preamble(den_lead, alpha_obj):
    """Short scoping preamble prepended when WolfeDen boots the Den Lead (Meta-Alpha) seat."""
    dl = den_lead if isinstance(den_lead, dict) else {}
    alpha_obj = alpha_obj if isinstance(alpha_obj, dict) else {}
    name = str(alpha_obj.get("name") or dl.get("alpha_handle") or "Den Lead").strip()
    handle = str(alpha_obj.get("handle") or dl.get("alpha_handle") or "").strip()
    lines = [
        "[WolfeDen Den Lead Seat | Level 4 Meta-Alpha]",
        "You are %s (%s), the Den Lead operating at All Projects scope (WOLFEDEN_SCOPE=den)."
        % (name, ("(at)" + handle) if handle else "den_lead"),
        "Model stack: %s | Direct-wake policy: %s | Alpha Tier-2 solver: %s"
        % (
            dl.get("model_stack_id") or "claude",
            dl.get("direct_wake_policy") or "only_when_no_live_lead",
            "enabled" if dl.get("can_solve_alpha_permissions", True) else "disabled",
        ),
        "Rules: coordinate with other projects through their Project Lead Alphas via #<slug> Bridge; "
        "direct cross-project replies are only allowed when a project has no live Lead Alpha seat; "
        "resolve Tier-2 Alpha/Beta/Pup permission prompts across non-human_only projects without touching Tier-3 human-only guardrails.",
    ]
    return "\n".join(lines).replace("@", "(at)")


def _find_live_den_lead_seat(den_lead=None, *, sessions=None):
    """Return ``(session_dict_or_None, status_str)`` for the configured Den Lead seat."""
    dl = den_lead if isinstance(den_lead, dict) else _projects.load_den_lead()
    existing_tid = str(dl.get("thread_id") or "").strip()
    if not existing_tid:
        return None, "offline"
    try:
        archived_ids = set(_clean_archived_ids(_read_wolfeden_config().get("archived_ids")))
    except (OSError, ValueError):
        archived_ids = set()
    session_list = _list_sessions() if sessions is None else sessions
    for s in session_list:
        sid = str(s.get("id") or "").strip()
        aliases = [str(a).strip() for a in (s.get("alias_ids") or ()) if a]
        if sid != existing_tid and existing_tid not in aliases:
            continue
        if s.get("archived") or sid in archived_ids or any(a in archived_ids for a in aliases):
            continue
        if str(s.get("status") or "").lower() in _DEAD_SEAT_STATUSES:
            continue
        if str(s.get("source") or "").lower() == "antigravity" or sid.startswith("antigravity:"):
            continue
        cwd = str(s.get("cwd") or "").strip()
        if cwd and not pathlib.Path(cwd).is_dir():
            continue
        is_claude = (
            str(s.get("source") or "").lower() == "claude"
            or sid.startswith("claude:")
        )
        if is_claude and not _ID_RE.match(str(s.get("session_id") or "")):
            continue
        is_running = (
            str(s.get("status") or "").lower() == "running"
            or _WARM_POOL.is_busy(sid)
        )
        return s, ("running" if is_running else "idle")
    return None, "offline"


def _enrich_den_lead(den_lead=None, *, sessions=None):
    """Return enriched Den Lead payload with Alpha persona, live seat_status, and #den inbox count."""
    dl = copy.deepcopy(den_lead) if isinstance(den_lead, dict) else _projects.load_den_lead()
    handle = str(dl.get("alpha_handle") or "").strip().lower()
    alpha_obj = _council.find_alpha(handle) if handle else None
    live_sess, seat_status = _find_live_den_lead_seat(dl, sessions=sessions)
    dl["alpha"] = copy.deepcopy(alpha_obj) if isinstance(alpha_obj, dict) else None
    dl["seat_status"] = seat_status
    dl["unread_inbox_count"] = _bridge.unread_inbox_count(_bridge.DEN_PROJECT_ID)
    if live_sess is not None:
        dl["live_session_title"] = str(live_sess.get("display_title") or live_sess.get("label") or live_sess.get("id") or "")
    else:
        dl["live_session_title"] = ""
    return dl


def _boot_den_lead_seat(den_lead, *, prompt_text="", payload=None):
    """Launch a fresh Den Lead (Meta-Alpha) seat; return ``(status, body)``."""
    dl = den_lead if isinstance(den_lead, dict) else _projects.load_den_lead()
    payload = payload if isinstance(payload, dict) else {}
    handle = str(payload.get("alpha_handle") or dl.get("alpha_handle") or "").strip().lstrip("@").lower()
    if not handle:
        return 400, {"error": "Den Lead has no alpha_handle configured"}
    alpha_obj = _council.find_alpha(handle)
    if alpha_obj is None:
        return 404, {"error": "alpha persona not found: %s" % handle}
    cwd = str(payload.get("cwd") or _get_default_cwd() or "").strip()
    if not cwd or not pathlib.Path(cwd).is_dir():
        return 400, {"error": "working directory does not exist"}
    model = _resolve_project_alpha_model(
        {"model_stack_id": payload.get("model_stack_id") or dl.get("model_stack_id") or "claude"},
        alpha_obj,
        requested_model=payload.get("model"),
    )
    mode = str(payload.get("permission_mode") or "acceptEdits").strip()
    effort = str(payload.get("effort") or "").strip()
    label = str(payload.get("label") or "").strip() or ("%s · Den Lead" % (alpha_obj.get("name") or handle))
    default_prompt = "Reporting in as Den Lead (Meta-Alpha) for WolfeDen across all projects. Ready to coordinate."
    seat_preamble = _build_den_lead_seat_preamble(dl, alpha_obj)
    launch_payload = {
        "model": model,
        "cwd": cwd,
        "permission_mode": mode,
        "effort": effort,
        "label": label,
        "prompt": seat_preamble + "\n\n" + (str(prompt_text or "").strip() or default_prompt),
        "tier": "den_lead",
        "project_id": "",
        "alpha_handle": alpha_obj["handle"],
        "force_api": bool(payload.get("force_api", False)),
        "confirm_api_fallback": bool(payload.get("confirm_api_fallback", False)),
    }
    old_tid = str(dl.get("thread_id") or "").strip()
    status, resp = _execute_launch(launch_payload, skip_alpha_upsert=True)
    if status != 202:
        return status, resp
    updates = {"alpha_handle": alpha_obj["handle"], "thread_id": resp["id"]}
    if payload.get("model_stack_id"):
        updates["model_stack_id"] = payload.get("model_stack_id")
    try:
        updated_dl = _projects.update_den_lead(updates)
        _sync_den_lead_tokens(old_tid, resp["id"], alpha_handle=alpha_obj["handle"])
    except (ValueError, LookupError, OSError) as exc:
        return 500, {"error": "could not record Den Lead seat: %s" % exc}
    return 202, {
        **resp,
        "reused": False,
        "thread_id": resp["id"],
        "den_lead": _enrich_den_lead(updated_dl),
        "alpha": alpha_obj,
        "model": resp.get("model") or model,
    }


def _deliver_bridge_message_to_thread(thread_id, message_text, *, is_bridge_reply=False):
    """Deliver one bridge envelope into a live thread. Returns ``(ok, error_text)``.

    Module-level so tests can exercise or patch internal delivery without a live server.
    """
    try:
        source, key = _decode_session_id(thread_id)
    except ValueError:
        return False, "invalid thread_id"
    if source == "antigravity":
        return False, "antigravity IDE transcripts are read-only"
    try:
        meta, _items, _total = _session_items(source, key, 0)
    except LookupError:
        return False, "session not found"
    cwd = str(meta.get("cwd") or "").strip()
    if not cwd or not pathlib.Path(cwd).is_dir():
        return False, "working directory no longer exists"
    if meta.get("archived") or str(meta.get("status") or "").lower() in _DEAD_SEAT_STATUSES:
        return False, "thread is not live/resumable"

    cfg = _read_wolfeden_config()
    warm_on = bool(cfg.get("warm_sessions_enabled", DEFAULT_WARM_SESSIONS_ENABLED))
    try:
        if source == "harness":
            model = meta.get("model")
            if not _is_valid_run_model(model):
                model = "deepseek"
            routing_pol = _providers.sanitize_routing_policy(cfg.get("routing_policy"))
            route = _providers.resolve_execution_route(model, routing_policy=routing_pol)
            eff_model = route.get("effective_model") or model
            effective_mode = meta.get("permission_mode") if meta.get("permission_mode") in ALLOWED_PERMISSION_MODES else "acceptEdits"
            session_id = meta.get("session_id")
            use_new_sid = not (session_id and _providers.is_valid_uuid(session_id))
            if use_new_sid:
                session_id = str(uuid.uuid4())
            if route.get("transport") == "agy_cli":
                _spawn_agy_run_thread(
                    run_id=key,
                    model=model,
                    cwd=cwd,
                    prompt_text=message_text,
                    effort="",
                    permission_mode=effective_mode,
                    existing_conversation_id=meta.get("agy_conversation_id"),
                )
                return True, ""
            if route.get("transport") == "claude_cli" and not _WARM_POOL.is_warm("harness:%s" % key):
                auth_res = _session_ops.check_claude_cli_auth(srv=sys.modules[__name__])
                if not auth_res.get("ok"):
                    return False, "auth_required: %s" % (
                        auth_res.get("error") or "Claude CLI is not authenticated"
                    )
            if warm_on or use_new_sid:
                try:
                    _WARM_POOL.send_message(
                        session_key="harness:%s" % key,
                        source="harness",
                        session_id=session_id,
                        cwd=cwd,
                        prompt_text=message_text,
                        model=eff_model,
                        effort="",
                        permission_mode=effective_mode,
                        run_id=key,
                        label=meta.get("label") or "",
                        new_session=use_new_sid,
                        auto_close_after_turn=(not warm_on),
                    )
                    return True, ""
                except RuntimeError as exc:
                    return False, str(exc)
                except OSError:
                    pass
            # Cold-spawn busy race: never stack a second worker on a session that
            # already has a turn in flight (harness meta may lag the warm pool).
            if _is_session_busy("harness:%s" % key, meta):
                return False, "session is already busy"
            _launch_worker(
                eff_model,
                cwd,
                effective_mode,
                key,
                meta.get("label") or "",
                _write_temp_text(message_text),
                resume_session_id=session_id,
            )
            return True, ""

        session_id = meta.get("session_id")
        if not session_id or not _ID_RE.match(str(session_id)):
            return False, "no session id"
        claude_mode = meta.get("permission_mode") if meta.get("permission_mode") in ALLOWED_PERMISSION_MODES else "acceptEdits"
        if not _WARM_POOL.is_warm(meta["id"]):
            auth_res = _session_ops.check_claude_cli_auth(srv=sys.modules[__name__])
            if not auth_res.get("ok"):
                return False, "auth_required: %s" % (
                    auth_res.get("error") or "Claude CLI is not authenticated"
                )
        if warm_on:
            try:
                _WARM_POOL.send_message(
                    session_key=meta["id"],
                    source="claude",
                    session_id=session_id,
                    cwd=cwd,
                    prompt_text=message_text,
                    model="",
                    effort="",
                    permission_mode=claude_mode,
                )
                return True, ""
            except RuntimeError as exc:
                return False, str(exc)
            except OSError:
                pass
        if _claude_active_pid(meta["id"]):
            return False, "session is already busy"
        task_file = _write_temp_text(message_text)
        proc = _spawn_claude_reply(session_id, cwd, task_file, permission_mode=claude_mode, thread_id=meta["id"])
        _ACTIVE_CLAUDE_PROCS[meta["id"]] = proc.pid
        return True, ""
    except (OSError, RuntimeError) as exc:
        return False, str(exc)


def _resolve_bridge_sender(caller, payload):
    """Derive the bridge sender fields from the caller (Alpha / Den Lead) or the request body (Human)."""
    caller = caller if isinstance(caller, dict) else {}
    payload = payload if isinstance(payload, dict) else {}
    if caller.get("kind") == "agent":
        if str(caller.get("tier") or "").strip().lower() == "den_lead":
            dl = _projects.load_den_lead()
            return {
                "from_project_id": _bridge.DEN_PROJECT_ID,
                "from_project_name": _bridge.DEN_PROJECT_NAME,
                "from_alpha_handle": str(caller.get("alpha_handle") or dl.get("alpha_handle") or "").strip(),
                "from_thread_id": str(caller.get("thread_id") or "").strip(),
            }
        from_pid = str(caller.get("project_id") or "").strip()
        from_proj = _projects.get_project(from_pid) if from_pid else None
        return {
            "from_project_id": from_pid,
            "from_project_name": (from_proj or {}).get("name") or from_pid,
            "from_alpha_handle": str(caller.get("alpha_handle") or (from_proj or {}).get("lead_alpha_handle") or "").strip(),
            "from_thread_id": str(caller.get("thread_id") or "").strip(),
        }
    req_pid = str(payload.get("from_project_id") or "").strip()
    if req_pid:
        req_proj = _bridge.resolve_project_target(req_pid)
        req_pid = req_proj["id"] if req_proj else req_pid
    return {
        "from_project_id": req_pid,
        "from_project_name": str(payload.get("from_project_name") or "").strip(),
        "from_alpha_handle": str(payload.get("from_alpha_handle") or "human").strip(),
        "from_thread_id": str(payload.get("from_thread_id") or "").strip(),
    }


def _inject_project_memory_preamble(prompt_body, project_id):
    """Prepend the project's bounded memory preamble to a launch prompt body."""
    pid = "" if project_id is None else str(project_id).strip()
    if not pid:
        return prompt_body
    body = "" if prompt_body is None else str(prompt_body)
    try:
        proj = _projects.get_project(pid)
    except Exception:
        return body
    if proj is None:
        return body
    try:
        preamble = _memory.render_project_memory_preamble(
            proj["id"],
            project_name=proj.get("name") or "",
            root_cwd=proj.get("root_cwd") or proj.get("cwd"),
            projects_dir=_projects._resolve_projects_dir(),
        )
    except Exception:
        return body
    if not preamble or preamble in body:
        return body
    if body.startswith(_ALPHA_STANDING_RULE_NOTICE):
        rest = body[len(_ALPHA_STANDING_RULE_NOTICE):].lstrip("\n")
        tail = ("\n\n" + rest) if rest else ""
        return _ALPHA_STANDING_RULE_NOTICE + "\n\n" + preamble + tail
    return preamble + "\n\n" + body


def _strip_nul_bytes(text):
    """Remove embedded NUL bytes, which subprocess.Popen rejects on every platform."""
    if text is None:
        return ""
    return str(text).replace(chr(0), "")


_SPEND_GUARD_LOCK = threading.Lock()
_SPEND_GUARD_COMPUTE_LOCK = threading.Lock()
_SPEND_GUARD_CACHE = {"ts": 0.0, "data": None, "profile_sig": None}
WOLFEDEN_CLAUDE_QUOTA_PATH = pathlib.Path.home() / ".claude" / "wolfeden-claude-quota.json"
CLAUDE_DESKTOP_USAGE_MAX_AGE_SECONDS = 6 * 3600
CLAUDE_STATUSLINE_QUOTA_MAX_AGE_SECONDS = 24 * 3600
CLAUDE_OAUTH_POLL_SECONDS = 300.0
_CLAUDE_QUOTA_LOCK = threading.Lock()
_CLAUDE_QUOTA_CACHE = {"ts": 0.0, "data": None, "oauth_attempt_ts": 0.0}
# Realtime Antigravity (Gemini) quota via `agy usage --json`, with a persisted snapshot fallback.
WOLFEDEN_ANTIGRAVITY_QUOTA_PATH = pathlib.Path.home() / ".claude" / "wolfeden-antigravity-quota.json"
ANTIGRAVITY_QUOTA_CACHE_TTL_SECONDS = 60.0
ANTIGRAVITY_QUOTA_POLL_SECONDS = 120.0
ANTIGRAVITY_QUOTA_BACKOFF_SECONDS = 300.0
ANTIGRAVITY_QUOTA_SNAPSHOT_MAX_AGE_SECONDS = 24 * 3600
_AGY_USAGE_SUBPROCESS_ENABLED = True
_ANTIGRAVITY_QUOTA_LOCK = threading.Lock()
_ANTIGRAVITY_QUOTA_CACHE = {"ts": 0.0, "data": None, "attempt_ts": 0.0, "backoff_until": 0.0}
# Realtime Codex (GPT) quota via the ChatGPT OAuth usage API, with a local
# rollout-JSONL rate_limits snapshot and a persisted snapshot as fallbacks.
WOLFEDEN_CODEX_QUOTA_PATH = pathlib.Path.home() / ".claude" / "wolfeden-codex-quota.json"
CODEX_AUTH_PATH = pathlib.Path.home() / ".codex" / "auth.json"
CODEX_SESSIONS_DIR = pathlib.Path.home() / ".codex" / "sessions"
CODEX_QUOTA_CACHE_TTL_SECONDS = 60.0
CODEX_OAUTH_POLL_SECONDS = 300.0
CODEX_OAUTH_BACKOFF_SECONDS = 600.0
CODEX_QUOTA_SNAPSHOT_MAX_AGE_SECONDS = 24 * 3600
CODEX_SESSION_SNAPSHOT_MAX_AGE_SECONDS = 6 * 3600
CODEX_USAGE_API_URL = "https://chatgpt.com/backend-api/wham/usage"
_CODEX_QUOTA_LOCK = threading.Lock()
_CODEX_QUOTA_CACHE = {"ts": 0.0, "data": None, "oauth_attempt_ts": 0.0, "backoff_until": 0.0}

# Strict id pattern for run ids and Claude session ids (no separators, no traversal).
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

# Windows process flags / constants
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008


def _utcnow():
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt):
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_ts(value):
    """Parse an ISO-8601 string into an aware UTC datetime (or None)."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def _pid_alive(pid):
    """True if the process for this PID is still running (Windows-aware)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _valid_claude_model(value):
    if value in ALLOWED_CLAUDE_MODELS:
        return True
    return isinstance(value, str) and value.startswith("claude-") and bool(_ID_RE.match(value))


def _kill_pid_tree(pid):
    """Terminate a process and all its children (Windows-aware)."""
    if not isinstance(pid, int) or pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
            creationflags=CREATE_NO_WINDOW,
        )
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def _claude_active_pid(session_key):
    pid = _ACTIVE_CLAUDE_PROCS.get(session_key)
    if pid and _pid_alive(pid):
        return pid
    _ACTIVE_CLAUDE_PROCS.pop(session_key, None)
    return None


def _write_temp_text(text, suffix=".md"):
    """Write UTF-8 (no BOM) text to a temp file and return its path."""
    fd, name = tempfile.mkstemp(prefix="wolfeden-", suffix=suffix)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    return name


_WORKTREE_RUNS_CACHE_LOCK = threading.Lock()
_WORKTREE_RUNS_CACHE = {"ts": 0.0, "key": None, "wt_dir": None, "wt_mtime": 0, "dirs": ()}
_ALL_RUNS_DIRS_CACHE = {"ts": 0.0, "key": None, "dirs": ()}
_WORKTREE_RUNS_TTL_SECONDS = 30.0


def _invalidate_worktree_runs_cache():
    with _WORKTREE_RUNS_CACHE_LOCK:
        _WORKTREE_RUNS_CACHE.update({"ts": 0.0, "key": None, "wt_dir": None, "wt_mtime": 0, "dirs": ()})
        _ALL_RUNS_DIRS_CACHE.update({"ts": 0.0, "key": None, "dirs": ()})


def _dir_mtime_ns(path_obj):
    if path_obj is None:
        return 0
    try:
        return os.stat(path_obj).st_mtime_ns
    except OSError:
        return 0


def _discover_worktree_runs_dirs(runs_dir):
    """Worktree runs dirs sharing this repo's git common dir (derived from runs_dir, never ROOT)."""
    key = str(runs_dir)
    now = time.monotonic()
    with _WORKTREE_RUNS_CACHE_LOCK:
        if (
            _WORKTREE_RUNS_CACHE["key"] == key
            and (now - _WORKTREE_RUNS_CACHE["ts"]) < _WORKTREE_RUNS_TTL_SECONDS
        ):
            wt_dir = _WORKTREE_RUNS_CACHE["wt_dir"]
            if wt_dir is None or _dir_mtime_ns(wt_dir) == _WORKTREE_RUNS_CACHE["wt_mtime"]:
                return list(_WORKTREE_RUNS_CACHE["dirs"])
    found = []
    try:
        runs_dir = pathlib.Path(runs_dir)
        if runs_dir.name != "runs" or runs_dir.parent.name != "packrun" or runs_dir.parent.parent.name != "packages":
            return found
        repo_dir = runs_dir.parent.parent.parent
        dotgit = repo_dir / ".git"
        common_git = None
        if dotgit.is_dir():
            common_git = dotgit
        elif dotgit.is_file():
            try:
                raw = dotgit.read_text(encoding="utf-8", errors="replace")
            except OSError:
                raw = ""
            for line in raw.splitlines():
                if line.lower().startswith("gitdir:"):
                    gd = pathlib.Path(line.split(":", 1)[1].strip())
                    if not gd.is_absolute():
                        gd = repo_dir / gd
                    gd = pathlib.Path(os.path.normpath(str(gd)))
                    if gd.parent.name.lower() == "worktrees":
                        common_git = gd.parent.parent
                        if (common_git.parent / "packages" / "packrun" / "runs").is_dir():
                            found.append(common_git.parent / "packages" / "packrun" / "runs")
                    break
        # Track the worktrees dir even when it does not exist yet: its mtime changing
        # (or flipping 0 -> non-zero on creation) is what invalidates this cached result.
        wt_dir = (common_git if common_git is not None else repo_dir / ".git") / "worktrees"
        if wt_dir.is_dir():
            for gitdir_file in wt_dir.glob("*/gitdir"):
                try:
                    raw = gitdir_file.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    continue
                if not raw:
                    continue
                wt_path = pathlib.Path(raw)
                if not wt_path.is_absolute():
                    wt_path = gitdir_file.parent / wt_path
                wt_root = pathlib.Path(os.path.normpath(str(wt_path))).parent
                candidate = wt_root / "packages" / "packrun" / "runs"
                if candidate.is_dir():
                    found.append(candidate)
    except OSError:
        return found
    with _WORKTREE_RUNS_CACHE_LOCK:
        _WORKTREE_RUNS_CACHE.update({
            "ts": now,
            "key": key,
            "wt_dir": wt_dir,
            "wt_mtime": _dir_mtime_ns(wt_dir),
            "dirs": tuple(found),
        })
    return found


def _all_runs_dirs():
    wt_dirs = _discover_worktree_runs_dirs(RUNS_DIR)
    legacy = pathlib.Path(PROJECTS_DIR).parent / "packrun-runs"
    legacy_exists = legacy.is_dir()
    key = (
        str(RUNS_DIR),
        tuple(str(d) for d in EXTRA_RUNS_DIRS),
        str(PROJECTS_DIR),
        tuple(str(d) for d in wt_dirs),
        legacy_exists,
    )
    with _WORKTREE_RUNS_CACHE_LOCK:
        if (
            _ALL_RUNS_DIRS_CACHE["key"] == key
            and (time.monotonic() - _ALL_RUNS_DIRS_CACHE["ts"]) < _WORKTREE_RUNS_TTL_SECONDS
        ):
            return list(_ALL_RUNS_DIRS_CACHE["dirs"])
    candidates = [RUNS_DIR, *EXTRA_RUNS_DIRS, *wt_dirs, *([legacy] if legacy_exists else [])]
    dirs = []
    seen = set()
    for cand in candidates:
        if cand is None:
            continue
        try:
            norm = os.path.normcase(os.path.normpath(str(pathlib.Path(cand).resolve())))
        except OSError:
            norm = os.path.normcase(os.path.normpath(str(cand)))
        if norm in seen:
            continue
        seen.add(norm)
        dirs.append(cand)
    with _WORKTREE_RUNS_CACHE_LOCK:
        _ALL_RUNS_DIRS_CACHE.update({"ts": time.monotonic(), "key": key, "dirs": tuple(dirs)})
    return dirs


_WOLFEDEN_CONFIG_LOCK = threading.RLock()


def _read_wolfeden_config_strict():
    """Read wolfeden.json under lock, retrying transient Windows sharing errors instead of silently returning {}."""
    with _WOLFEDEN_CONFIG_LOCK:
        if not WOLFEDEN_CONFIG_PATH.is_file():
            return {}
        last_err = None
        for attempt in range(6):
            try:
                raw = WOLFEDEN_CONFIG_PATH.read_text(encoding="utf-8")
                data = json.loads(raw)
                return data if isinstance(data, dict) else {}
            except FileNotFoundError:
                return {}
            except ValueError:
                return {}
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.015 * (attempt + 1))
        if last_err is not None:
            raise last_err
        return {}


def _read_wolfeden_config():
    try:
        return _read_wolfeden_config_strict()
    except OSError:
        return {}


def _write_wolfeden_config(updates):
    with _WOLFEDEN_CONFIG_LOCK:
        data = _read_wolfeden_config_strict()
        data.update(updates)
        WOLFEDEN_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=2) + "\n"
        tmp_path = WOLFEDEN_CONFIG_PATH.with_name(
            ".%s.%d.%d.tmp" % (WOLFEDEN_CONFIG_PATH.name, os.getpid(), threading.get_ident())
        )
        try:
            tmp_path.write_text(payload, encoding="utf-8", newline="\n")
            last_err = None
            for attempt in range(6):
                try:
                    os.replace(str(tmp_path), str(WOLFEDEN_CONFIG_PATH))
                    last_err = None
                    break
                except PermissionError as exc:
                    last_err = exc
                    time.sleep(0.015 * (attempt + 1))
            if last_err is not None:
                raise last_err
        except OSError:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise
        _invalidate_sessions_cache()
        return data


def _next_prefs_version(cfg):
    try:
        cur = int(cfg.get("prefs_version") or 0)
    except (TypeError, ValueError):
        cur = 0
    return max(0, cur) + 1


def _read_prefs_version(cfg):
    try:
        return max(0, int(cfg.get("prefs_version") or 0))
    except (TypeError, ValueError):
        return 0


_THREAD_ID_RE = re.compile(r"^(?:harness|claude|antigravity):[A-Za-z0-9._-]{1,512}$")


def _validate_thread_id(raw_id):
    """Return canonical thread id string if valid, else None."""
    if not isinstance(raw_id, str):
        return None
    tid = raw_id.strip()
    if not tid or ".." in tid or not _THREAD_ID_RE.match(tid):
        return None
    return tid


def _canonical_id_for_alias(tid):
    """Map a known alias thread id (e.g. antigravity:<cid>) to its canonical id when indexed."""
    with _ALIAS_MAP_LOCK:
        mapped = _ALIAS_TO_CANONICAL.get(tid)
    return mapped or tid


def _aliases_for_canonical(canonical_tid):
    """Return all known alias thread ids currently mapped to canonical_tid."""
    with _ALIAS_MAP_LOCK:
        return [alias for alias, canon in _ALIAS_TO_CANONICAL.items() if canon == canonical_tid and alias != canonical_tid]


# --- runtime thread tokens (bearer auth for agent callers) ------------------------------------

RUNTIME_TOKENS_PATH = pathlib.Path.home() / ".wolfepack" / "runtime-tokens.json"
_THREAD_TOKENS_LOCK = threading.RLock()
_THREAD_TOKENS = {}  # token -> {thread_id, tier, project_id, alpha_handle, created_at, updated_at}
_THREAD_TO_TOKEN = {}  # thread_id -> token
_THREAD_TOKENS_LOADED_PATH = None


def _runtime_tokens_path():
    """Resolve the runtime-token store path (WOLFEPACK_RUNTIME_TOKENS_PATH env > default)."""
    override = str(os.environ.get("WOLFEPACK_RUNTIME_TOKENS_PATH") or "").strip()
    if override:
        return pathlib.Path(override)
    return pathlib.Path(RUNTIME_TOKENS_PATH)


def _reset_runtime_tokens_cache():
    """Drop the in-memory token caches (hermetic tests / path switches)."""
    global _THREAD_TOKENS_LOADED_PATH
    with _THREAD_TOKENS_LOCK:
        _THREAD_TOKENS.clear()
        _THREAD_TO_TOKEN.clear()
        _THREAD_TOKENS_LOADED_PATH = None


def _load_runtime_tokens_unlocked(target_path):
    global _THREAD_TOKENS_LOADED_PATH
    path_str = str(pathlib.Path(target_path).resolve())
    if _THREAD_TOKENS_LOADED_PATH == path_str:
        return
    _THREAD_TOKENS.clear()
    _THREAD_TO_TOKEN.clear()
    _THREAD_TOKENS_LOADED_PATH = path_str
    try:
        raw = pathlib.Path(target_path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return
    try:
        parsed = json.loads(raw)
    except ValueError:
        return
    if not isinstance(parsed, dict):
        return
    tokens = parsed.get("tokens")
    if not isinstance(tokens, dict):
        return
    for token, rec in tokens.items():
        if not isinstance(token, str) or not token or not isinstance(rec, dict):
            continue
        tid = _validate_thread_id(str(rec.get("thread_id") or ""))
        if not tid:
            continue
        rec_copy = {
            "thread_id": tid,
            "tier": str(rec.get("tier") or "pup").strip().lower(),
            "project_id": str(rec.get("project_id") or "").strip(),
            "alpha_handle": str(rec.get("alpha_handle") or "").strip(),
            "created_at": str(rec.get("created_at") or ""),
            "updated_at": str(rec.get("updated_at") or ""),
        }
        _THREAD_TOKENS[token] = rec_copy
        _THREAD_TO_TOKEN[tid] = token


def _persist_runtime_tokens_unlocked(target_path):
    """Atomically write the token store (temp file + os.replace, UTF-8 LF, 0600 on POSIX)."""
    target = pathlib.Path(target_path)
    payload = {
        "version": 1,
        "tokens": {
            token: dict(rec)
            for token, rec in _THREAD_TOKENS.items()
            if isinstance(token, str) and token
        },
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        if os.name != "nt":
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
        os.replace(str(tmp_path), str(target))
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def _issue_thread_token(thread_id, *, project_id=None, tier=None, alpha_handle=None):
    """Issue (or reuse) the runtime bearer token for a thread id and persist it."""
    tid = _validate_thread_id(str(thread_id or ""))
    if not tid:
        raise ValueError("invalid thread_id")
    now_iso = _iso(_utcnow())
    with _THREAD_TOKENS_LOCK:
        _load_runtime_tokens_unlocked(_runtime_tokens_path())
        existing_token = _THREAD_TO_TOKEN.get(tid)
        if existing_token:
            token = existing_token
            rec = _THREAD_TOKENS[token]
        else:
            token = secrets.token_hex(32)
            rec = {
                "thread_id": tid,
                "tier": "pup",
                "project_id": "",
                "alpha_handle": "",
                "created_at": now_iso,
                "updated_at": now_iso,
            }
            _THREAD_TOKENS[token] = rec
            _THREAD_TO_TOKEN[tid] = token
        if project_id is not None and str(project_id).strip() != rec["project_id"]:
            rec["project_id"] = str(project_id).strip()
            rec["updated_at"] = now_iso
        if tier is not None and str(tier).strip().lower() != rec["tier"]:
            rec["tier"] = str(tier).strip().lower()
            rec["updated_at"] = now_iso
        if alpha_handle is not None and str(alpha_handle).strip() != rec["alpha_handle"]:
            rec["alpha_handle"] = str(alpha_handle).strip()
            rec["updated_at"] = now_iso
        try:
            _persist_runtime_tokens_unlocked(_runtime_tokens_path())
        except OSError:
            pass
        return token


def _lookup_thread_token(token):
    """Return a shallow copy of a token record, or None when unknown."""
    clean = str(token or "").strip()
    if not clean:
        return None
    with _THREAD_TOKENS_LOCK:
        _load_runtime_tokens_unlocked(_runtime_tokens_path())
        matched = None
        for known in _THREAD_TOKENS:
            if secrets.compare_digest(known, clean):
                matched = known
                break
        if matched is None:
            return None
        return dict(_THREAD_TOKENS[matched])


def _sync_den_lead_tokens(old_tid, new_tid, alpha_handle=""):
    """Demote a previous Den Lead thread's runtime token (if any) and upgrade/issue the new one."""
    old_clean = _validate_thread_id(str(old_tid or ""))
    new_clean = _validate_thread_id(str(new_tid or ""))
    if old_clean and old_clean != new_clean:
        with _THREAD_TOKENS_LOCK:
            _load_runtime_tokens_unlocked(_runtime_tokens_path())
            existing_tok = _THREAD_TO_TOKEN.get(old_clean)
            if existing_tok and existing_tok in _THREAD_TOKENS:
                rec = _THREAD_TOKENS[existing_tok]
                if rec.get("tier") == "den_lead":
                    fallback_tier = "alpha"
                    if old_clean.startswith("harness:"):
                        run_id = old_clean.split(":", 1)[1]
                        mp, _ = _find_harness_files(run_id)
                        try:
                            if mp.is_file():
                                meta = json.loads(mp.read_text(encoding="utf-8"))
                                if isinstance(meta, dict):
                                    m_role = str(meta.get("role") or "").strip().lower()
                                    if m_role in ("alpha", "beta", "pup"):
                                        fallback_tier = m_role
                        except (OSError, ValueError):
                            pass
                    rec["tier"] = fallback_tier
                    rec["updated_at"] = _iso(_utcnow())
                    try:
                        _persist_runtime_tokens_unlocked(_runtime_tokens_path())
                    except OSError:
                        pass
    if new_clean:
        try:
            return _issue_thread_token(
                new_clean,
                project_id="",
                tier="den_lead",
                alpha_handle=str(alpha_handle or "").strip(),
            )
        except (OSError, ValueError):
            return None
    return None


def _resolve_thread_authoritative_identity(tid):
    """Resolve (tier, project_id, alpha_handle) for a thread id from den-lead, projects state and harness meta.

    Fails closed: an unknown thread defaults to tier "pup", never to "human".
    """
    try:
        dl = _projects.load_den_lead()
        if tid and str(dl.get("thread_id") or "").strip() == tid:
            return "den_lead", "", str(dl.get("alpha_handle") or "").strip()
    except (OSError, ValueError):
        pass
    tier = ""
    project_id = ""
    alpha_handle = ""
    with _THREAD_TOKENS_LOCK:
        _load_runtime_tokens_unlocked(_runtime_tokens_path())
        tok = _THREAD_TO_TOKEN.get(tid)
        if tok:
            rec = _THREAD_TOKENS[tok]
            tier = rec["tier"]
            project_id = rec["project_id"]
            alpha_handle = rec["alpha_handle"]
    st = _projects.load_projects_state()
    t_proj = st.get("thread_projects") or {}
    mapped_pid = str(t_proj.get(tid) or "").strip()
    for proj in st.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        if str(proj.get("lead_thread_id") or "").strip() == tid:
            tier = "alpha"
            alpha_handle = str(proj.get("lead_alpha_handle") or "").strip()
            if not mapped_pid:
                mapped_pid = str(proj.get("id") or "").strip()
            break
    if mapped_pid:
        project_id = mapped_pid
    if not tier or not project_id:
        run_id = tid.split(":", 1)[1] if ":" in tid else ""
        if tid.startswith("harness:") and run_id:
            meta_path, _ = _find_harness_files(run_id)
            try:
                if meta_path.is_file():
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        if not tier:
                            tier = str(meta.get("role") or "").strip().lower()
                        if not project_id:
                            project_id = str(meta.get("project_id") or "").strip()
            except (OSError, ValueError):
                pass
    if not project_id:
        project_id = _resolve_session_project_id(tid, thread_projects=t_proj)
    if not tier:
        tier = "pup"
    return tier, project_id, alpha_handle


class _SidebarSseHub:
    """Thread-safe pub/sub fan-out for live sidebar SSE events (previews & prefs)."""

    def __init__(self, max_queue=64, max_subscribers=64):
        self._lock = threading.Lock()
        self._subscribers = set()
        self._max_queue = max_queue
        self._max_subscribers = max_subscribers

    def subscribe(self):
        q = queue.Queue(maxsize=self._max_queue)
        with self._lock:
            if len(self._subscribers) >= self._max_subscribers:
                return None
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q):
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_name, payload):
        with self._lock:
            subs = list(self._subscribers)
        item = (str(event_name), dict(payload) if isinstance(payload, dict) else payload)
        for q in subs:
            try:
                q.put_nowait(item)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(item)
                except queue.Full:
                    pass

    def shutdown(self):
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass


_SIDEBAR_SSE_HUB = _SidebarSseHub()

# --- archived-ids policy ---------------------------------------------------------------
# archived_ids keeps every entry: staleness is garbage-collected against the live
# session scan (_gc_archived_ids) instead of a FIFO cap, so a long-lived install never
# loses archive state to the old 500-entry limit. pinned_ids keeps the historic cap.
ARCHIVED_IDS_LIMIT = None
ARCHIVED_GC_GRACE_SECONDS = 300.0
_HARNESS_RUN_TS_RE = re.compile(r"^harness:(\d{8})-(\d{6})(?:-|$)")


def _append_id_capped(id_list, tid, limit=500):
    """Append tid to id_list if absent, evicting oldest entries from the front if over limit.

    ``limit=None`` disables eviction entirely (archived_ids), whose staleness is
    garbage-collected against live sessions instead of a FIFO cap.
    """
    if tid in id_list:
        return
    id_list.append(tid)
    if limit is not None and len(id_list) > limit:
        del id_list[:-limit]


def _clean_archived_ids(raw):
    """Sanitize archived_ids with no length cap: staleness is GC'd, not FIFO-evicted."""
    return _clean_id_list(raw, limit=ARCHIVED_IDS_LIMIT)


def _snapshot_sessions_for_gc(sessions=None):
    """Session rows for the archived-ids GC: caller-supplied, else a cache-preserving live scan.

    A live scan rebuilds the global alias map; preserve any mapping it drops
    (setdefault keeps fresh live entries winning) so this snapshot carries no
    alias-map side effects. Callers must invoke this OUTSIDE _WOLFEDEN_CONFIG_LOCK.
    """
    if sessions is not None:
        return list(sessions)
    with _ALIAS_MAP_LOCK:
        prev_aliases = dict(_ALIAS_TO_CANONICAL)
    try:
        return list(_list_sessions())
    finally:
        if prev_aliases:
            with _ALIAS_MAP_LOCK:
                for k_a, v_a in prev_aliases.items():
                    _ALIAS_TO_CANONICAL.setdefault(k_a, v_a)


def _is_recent_harness_id(tid, ref_now_ts=None):
    """True when a harness: id embeds a UTC run timestamp inside the GC grace window."""
    m = _HARNESS_RUN_TS_RE.match(str(tid or ""))
    if not m:
        return False
    try:
        run_dt = datetime.datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return False
    run_ts = run_dt.replace(tzinfo=datetime.timezone.utc).timestamp()
    ref = time.time() if ref_now_ts is None else float(ref_now_ts)
    return (ref - run_ts) <= ARCHIVED_GC_GRACE_SECONDS


def _gc_archived_ids(archived_ids, sessions=None, *, preserve_ids=None, now_ts=None):
    """Drop archived ids that no longer point at anything real before the list is written.

    An id is kept when it (or its canonical form) belongs to a scanned session, is
    explicitly protected, maps through the global alias table to a live id, or names
    a harness run that exists on disk or was created inside the grace window.
    Prefixed ids (harness:/claude:/antigravity:) are only dropped when their source
    scanner actually produced rows, so an empty or partial scan can never wipe the
    archive. ``sessions`` is an already-taken snapshot (``None`` takes a fresh one);
    an empty scan is a no-op (fail-safe), never a wipe.
    """
    cleaned = _clean_archived_ids(archived_ids)
    if sessions is None:
        sessions = _snapshot_sessions_for_gc()
    else:
        sessions = list(sessions)
    if not sessions:
        # Fail-safe: an empty scan says nothing about liveness - keep everything.
        return cleaned
    known_ids = set()
    alias_to_canon = {}
    present_sources = set()
    for s in sessions:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "").strip()
        src = str(s.get("source") or "").strip().lower()
        if sid:
            known_ids.add(sid)
            canon = _canonical_id_for_alias(sid)
            if canon:
                known_ids.add(canon)
            if src:
                present_sources.add(src)
            elif sid.startswith("harness:"):
                present_sources.add("harness")
            elif sid.startswith("claude:"):
                present_sources.add("claude")
            elif sid.startswith("antigravity:"):
                present_sources.add("antigravity")
        for aid in (s.get("alias_ids") or ()):
            aid_s = str(aid or "").strip()
            if not aid_s:
                continue
            known_ids.add(aid_s)
            if sid and aid_s != sid:
                alias_to_canon.setdefault(aid_s, _canonical_id_for_alias(sid))
        is_sub = bool(s.get("is_subagent"))
        canon_sid = _canonical_id_for_alias(sid) if sid else ""
        for field in ("session_id", "agy_conversation_id"):
            val = str(s.get(field) or "").strip()
            if val:
                for pref in ("claude:", "antigravity:"):
                    akey = pref + val
                    known_ids.add(akey)
                    if not is_sub and canon_sid and akey != canon_sid:
                        alias_to_canon.setdefault(akey, canon_sid)
        for val in (s.get("prior_session_ids") or ()):
            val_s = str(val or "").strip()
            if val_s:
                for pref in ("claude:", "antigravity:"):
                    akey = pref + val_s
                    known_ids.add(akey)
                    if not is_sub and canon_sid and akey != canon_sid:
                        alias_to_canon.setdefault(akey, canon_sid)
    with _ALIAS_MAP_LOCK:
        global_alias = dict(_ALIAS_TO_CANONICAL)
    protected = set()
    for p in (preserve_ids or ()):
        p_s = str(p or "").strip()
        if not p_s:
            continue
        protected.add(p_s)
        canon_p = _canonical_id_for_alias(p_s)
        if canon_p:
            protected.add(canon_p)
    kept = []
    seen_kept = set()
    for raw_id in cleaned:
        rid = str(raw_id or "").strip()
        if not rid:
            continue
        decision = None
        if rid in protected or rid in known_ids:
            decision = alias_to_canon.get(rid, rid)
        else:
            mapped = global_alias.get(rid)
            mapped = str(mapped).strip() if isinstance(mapped, str) else ""
            if mapped and (mapped in known_ids or mapped in protected):
                decision = alias_to_canon.get(mapped, mapped)
        if decision is None:
            if rid.startswith("harness:"):
                run_key = rid.split(":", 1)[1].strip()
                on_disk = False
                disk_check_failed = False
                if run_key:
                    try:
                        meta_path_h, _ev = _find_harness_files(run_key)
                        on_disk = bool(meta_path_h and meta_path_h.is_file())
                    except Exception:
                        disk_check_failed = True
                if disk_check_failed or on_disk or _is_recent_harness_id(rid, now_ts):
                    decision = rid
                elif "harness" not in present_sources:
                    # The scan saw no harness rows at all - fail-safe, keep the id.
                    decision = rid
            elif decision is None and rid.startswith("claude:"):
                if "claude" not in present_sources:
                    decision = rid
            elif decision is None and rid.startswith("antigravity:"):
                if "antigravity" not in present_sources:
                    decision = rid
        if decision is None:
            continue
        if decision in seen_kept:
            continue
        seen_kept.add(decision)
        kept.append(decision)
    return kept


def _canonical_pref_keys(tid, alias_ids=None):
    """Resolve tid to its canonical id and collect every stale key that must be cleaned up.

    Returns (tid, extra_keys) where extra_keys holds the pre-canonicalization id, any
    validated caller-supplied alias ids, and every alias currently mapped to the
    canonical id — everything except the canonical id itself.
    """
    tid = _validate_thread_id(tid)
    if not tid:
        raise ValueError("invalid session id")
    extra_keys = set()
    if isinstance(alias_ids, (list, tuple, set)):
        for raw_a in alias_ids:
            aid = _validate_thread_id(raw_a)
            if aid:
                extra_keys.add(aid)
    canon_tid = _canonical_id_for_alias(tid)
    if canon_tid != tid:
        extra_keys.add(tid)
        tid = canon_tid
    extra_keys.update(_aliases_for_canonical(tid))
    extra_keys.discard(tid)
    return tid, extra_keys


def _set_thread_archived(thread_id, archived, alias_ids=None, cascade=True, *, caller=None, sessions=None):
    """Atomically archive or unarchive one thread under _WOLFEDEN_CONFIG_LOCK.

    When ``archived`` and ``cascade`` are both true, every eligible descendant of the
    thread is archived in the same atomic write. Descendants that are running/queued,
    carry a pending approval, or are pinned are skipped and reported back instead.
    ``caller`` enables per-child project fencing for agent callers; ``sessions`` lets
    the caller pass an already-resolved session list for the descendant walk.
    """
    tid, extra_keys = _canonical_pref_keys(thread_id, alias_ids)
    if not isinstance(archived, bool):
        raise ValueError("archived must be a boolean")
    if not isinstance(cascade, bool):
        raise ValueError("cascade must be a boolean")
    cascaded_ids = []
    skipped_running_ids = []
    skipped_pinned_ids = []
    skipped_approval_ids = []
    descendants = []
    session_list = None
    if archived:
        # Snapshot the session graph before taking the config lock: _list_sessions()
        # may need _SESSIONS_CACHE_LOCK and _WOLFEDEN_CONFIG_LOCK, and holding the
        # config lock across that call could deadlock against a concurrent scan.
        # The same snapshot feeds the archived-ids GC below (an empty scan is a
        # no-op there, never a wipe).
        session_list = _snapshot_sessions_for_gc(sessions)
    if archived and cascade:
        parent_index = collections.defaultdict(list)
        for s in session_list:
            if not isinstance(s, dict):
                continue
            raw_pid = s.get("parent_id")
            if not (isinstance(raw_pid, str) and raw_pid.strip()):
                continue
            pid = raw_pid.strip()
            parent_index[pid].append(s)
            canon_pid = _canonical_id_for_alias(pid)
            if canon_pid != pid:
                parent_index[canon_pid].append(s)
        is_agent_caller = isinstance(caller, dict) and caller.get("kind") == "agent"
        visited = {tid} | set(extra_keys)
        queue = collections.deque([tid])
        queue.extend(sorted(extra_keys))
        while queue:
            pkey = queue.popleft()
            for child in parent_index.get(pkey, ()):
                child_raw = str(child.get("id") or "").strip()
                if not child_raw:
                    continue
                child_keys = {_canonical_id_for_alias(child_raw), child_raw}
                for aid in (child.get("alias_ids") or ()):
                    aid_str = str(aid or "").strip()
                    if aid_str:
                        child_keys.add(aid_str)
                if child_keys & visited:
                    continue
                if is_agent_caller:
                    # Fence the walk: a child outside the caller's project (or a
                    # sibling for a Pup) is skipped entirely - never archived and
                    # never listed in the result.
                    allowed_c, _, _ = _session_ops.check_session_access(
                        caller, child, action="mutate", srv=sys.modules[__name__]
                    )
                    if not allowed_c:
                        continue
                visited.update(child_keys)
                descendants.append(child)
                queue.extend(child_keys)
    with _WOLFEDEN_CONFIG_LOCK:
        cfg = _read_wolfeden_config()
        archived_ids = _clean_archived_ids(cfg.get("archived_ids"))
        pinned_ids = _clean_id_list(cfg.get("pinned_ids"))
        pinned_set = set(pinned_ids)
        if archived:
            # Drop stale alias entries first so the canonical id counts once.
            archived_ids = [x for x in archived_ids if x not in extra_keys]
            _append_id_capped(archived_ids, tid, limit=ARCHIVED_IDS_LIMIT)
            remove_pins = {tid} | extra_keys
            pinned_ids = [x for x in pinned_ids if x not in remove_pins]
            for child in descendants:
                try:
                    cid, c_extra = _canonical_pref_keys(child.get("id"), child.get("alias_ids"))
                except ValueError:
                    continue
                if cid == tid:
                    continue
                st = str(child.get("status") or "").strip().lower()
                if st in ("running", "queued") or _WARM_POOL.is_busy(cid):
                    if cid not in skipped_running_ids:
                        skipped_running_ids.append(cid)
                    continue
                if (child.get("pending_approval_count") or 0) > 0 or bool(child.get("pending_approvals")) or bool(_APPROVALS.list_for_session(cid)):
                    if cid not in skipped_approval_ids:
                        skipped_approval_ids.append(cid)
                    continue
                c_keys = {cid} | set(c_extra)
                if c_keys & pinned_set:
                    if cid not in skipped_pinned_ids:
                        skipped_pinned_ids.append(cid)
                    continue
                archived_ids = [x for x in archived_ids if x not in c_extra]
                _append_id_capped(archived_ids, cid, limit=ARCHIVED_IDS_LIMIT)
                if cid not in cascaded_ids:
                    cascaded_ids.append(cid)
            # Garbage-collect ids that no longer point at anything live before the
            # write: the just-archived id and cascaded children are protected, and
            # an empty session scan is a no-op.
            archived_ids = _gc_archived_ids(
                archived_ids, sessions=session_list,
                preserve_ids={tid, *cascaded_ids})
        else:
            remove_arch = {tid} | extra_keys
            archived_ids = [x for x in archived_ids if x not in remove_arch]
        prefs_ver = _next_prefs_version(cfg)
        _write_wolfeden_config({"archived_ids": archived_ids, "pinned_ids": pinned_ids, "prefs_version": prefs_ver})
    _SIDEBAR_SSE_HUB.publish("prefs", {"archived_ids": archived_ids, "pinned_ids": pinned_ids, "prefs_version": prefs_ver})
    return {
        "id": tid,
        "archived": archived,
        "pinned": tid in pinned_ids,
        "archived_ids": archived_ids,
        "pinned_ids": pinned_ids,
        "prefs_version": prefs_ver,
        "cascaded_ids": cascaded_ids,
        "skipped_running_ids": skipped_running_ids,
        "skipped_pinned_ids": skipped_pinned_ids,
        "skipped_approval_ids": skipped_approval_ids,
    }


def _set_threads_archived(thread_ids, archived, *, sessions=None):
    """Atomically archive or unarchive a batch of threads under a single _WOLFEDEN_CONFIG_LOCK.

    ``sessions`` optionally supplies an already-resolved session list for the
    archived-ids garbage collection; ``None`` takes a fresh snapshot.
    """
    if not isinstance(thread_ids, list) or not thread_ids:
        raise ValueError("ids must be a non-empty list of strings")
    if len(thread_ids) > 500:
        raise ValueError("ids must contain at most 500 entries")
    if not isinstance(archived, bool):
        raise ValueError("archived must be a boolean")
    valid_ids = []
    seen = set()
    alias_keys = set()
    for raw_id in thread_ids:
        tid, extra = _canonical_pref_keys(raw_id)
        if tid not in seen:
            seen.add(tid)
            valid_ids.append(tid)
        alias_keys.update(extra)
    # Snapshot the session graph before the config lock (same deadlock guard as
    # _set_thread_archived); the snapshot feeds the archived-ids GC below.
    session_list = _snapshot_sessions_for_gc(sessions) if archived else None
    with _WOLFEDEN_CONFIG_LOCK:
        cfg = _read_wolfeden_config()
        archived_ids = _clean_archived_ids(cfg.get("archived_ids"))
        pinned_ids = _clean_id_list(cfg.get("pinned_ids"))
        if archived:
            # Drop stale alias entries first so each canonical id counts once.
            archived_ids = [x for x in archived_ids if x not in alias_keys]
            for tid in valid_ids:
                _append_id_capped(archived_ids, tid, limit=ARCHIVED_IDS_LIMIT)
            remove_pins = seen | alias_keys
            pinned_ids = [x for x in pinned_ids if x not in remove_pins]
            # Garbage-collect stale ids before the write: the archived batch is
            # protected and an empty session scan is a no-op.
            archived_ids = _gc_archived_ids(
                archived_ids, sessions=session_list, preserve_ids=seen)
        else:
            remove_arch = seen | alias_keys
            archived_ids = [x for x in archived_ids if x not in remove_arch]
        prefs_ver = _next_prefs_version(cfg)
        _write_wolfeden_config({"archived_ids": archived_ids, "pinned_ids": pinned_ids, "prefs_version": prefs_ver})
    _SIDEBAR_SSE_HUB.publish("prefs", {"archived_ids": archived_ids, "pinned_ids": pinned_ids, "prefs_version": prefs_ver})
    return {
        "archived": archived,
        "updated_ids": valid_ids,
        "archived_ids": archived_ids,
        "pinned_ids": pinned_ids,
        "prefs_version": prefs_ver,
    }


def _set_thread_pinned(thread_id, pinned, alias_ids=None):
    """Atomically pin or unpin one thread under _WOLFEDEN_CONFIG_LOCK."""
    tid, extra_keys = _canonical_pref_keys(thread_id, alias_ids)
    if not isinstance(pinned, bool):
        raise ValueError("pinned must be a boolean")
    with _WOLFEDEN_CONFIG_LOCK:
        cfg = _read_wolfeden_config()
        pinned_ids = _clean_id_list(cfg.get("pinned_ids"))
        archived_ids = _clean_archived_ids(cfg.get("archived_ids"))
        if pinned:
            # Drop stale alias entries first so the canonical id counts once toward the cap.
            pinned_ids = [x for x in pinned_ids if x not in extra_keys]
            _append_id_capped(pinned_ids, tid)
            remove_arch = {tid} | extra_keys
            archived_ids = [x for x in archived_ids if x not in remove_arch]
        else:
            remove_pins = {tid} | extra_keys
            pinned_ids = [x for x in pinned_ids if x not in remove_pins]
        prefs_ver = _next_prefs_version(cfg)
        _write_wolfeden_config({"pinned_ids": pinned_ids, "archived_ids": archived_ids, "prefs_version": prefs_ver})
    _SIDEBAR_SSE_HUB.publish("prefs", {"archived_ids": archived_ids, "pinned_ids": pinned_ids, "prefs_version": prefs_ver})
    return {
        "id": tid,
        "pinned": pinned,
        "archived": tid in archived_ids,
        "archived_ids": archived_ids,
        "pinned_ids": pinned_ids,
        "prefs_version": prefs_ver,
    }


def _sanitize_preview_text(raw, max_len=MAX_PREVIEW_LEN):
    """Strip ANSI/control/bidi format chars, collapse newlines & whitespace to single spaces, cap length."""
    if not isinstance(raw, str):
        return ""
    cleaned = _permissions.strip_ansi(raw)
    cleaned = cleaned.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    cleaned = "".join(
        ch for ch in cleaned
        if ord(ch) >= 32 and not (127 <= ord(ch) <= 159) and unicodedata.category(ch) != "Cf"
    )
    cleaned = " ".join(cleaned.split()).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned


_SNIPPET_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_SNIPPET_MD_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_SNIPPET_MD_LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_SNIPPET_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
MAX_SNIPPET_LEN = 180


def _extract_assistant_snippet(raw, max_len=MAX_SNIPPET_LEN):
    """Build a crisp, single-line plain-text fallback preview from an assistant reply."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    lines = []
    in_fence = False
    for raw_line in raw.splitlines():
        s = raw_line.strip()
        if s.startswith("```") or s.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence or not s:
            continue
        if _SNIPPET_MD_TABLE_SEP_RE.match(s):
            continue
        if s.startswith("<") and s.endswith(">") and len(s) < 60:
            continue
        s = _SNIPPET_MD_HEADING_RE.sub("", s)
        s = _SNIPPET_MD_LIST_RE.sub("", s)
        s = _SNIPPET_MD_LINK_RE.sub(r"\1", s)
        s = s.replace("**", "").replace("__", "").replace("`", "")
        s = s.lstrip("> ").strip()
        if not s:
            continue
        lines.append(s)
        if sum(len(x) for x in lines) >= max_len:
            break
    return _sanitize_preview_text(" ".join(lines), max_len=max_len)


def _clean_status_previews(raw, limit=500):
    """Sanitize {thread_id: {text, kind, updated_at}} map stored in ~/.claude/wolfeden.json."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for raw_k, raw_v in raw.items():
        tid = _validate_thread_id(raw_k)
        if not tid or not isinstance(raw_v, dict):
            continue
        text = _sanitize_preview_text(raw_v.get("text"))
        if not text:
            continue
        raw_kind = str(raw_v.get("kind") or "working").strip().lower()
        kind = raw_kind if raw_kind in ALLOWED_PREVIEW_KINDS else "working"
        raw_ts = raw_v.get("updated_at")
        updated_at = str(raw_ts).strip() if isinstance(raw_ts, str) and raw_ts.strip() else None
        out[tid] = {"text": text, "kind": kind, "updated_at": updated_at}
        if len(out) >= limit:
            break
    return out


def _resolve_preview_for_session(session_obj, previews):
    """Resolve status_preview entry for a session across canonical id, alias_ids, and agy/prior ids."""
    if not isinstance(session_obj, dict) or not previews:
        return None
    candidates = []
    sid = session_obj.get("id")
    if isinstance(sid, str) and sid:
        candidates.append(sid)
    for aid in (session_obj.get("alias_ids") or ()):
        if isinstance(aid, str) and aid and aid not in candidates:
            candidates.append(aid)
    sess_sid = session_obj.get("session_id")
    if isinstance(sess_sid, str) and sess_sid.strip():
        c_key = "claude:%s" % sess_sid.strip()
        if c_key not in candidates:
            candidates.append(c_key)
    agy_cid = session_obj.get("agy_conversation_id")
    if isinstance(agy_cid, str) and agy_cid.strip():
        agy_key = "antigravity:%s" % agy_cid.strip()
        if agy_key not in candidates:
            candidates.append(agy_key)
    for prior in (session_obj.get("prior_session_ids") or ()):
        if isinstance(prior, str) and prior.strip():
            ps = prior.strip()
            for p_key in ("antigravity:%s" % ps, "claude:%s" % ps):
                if p_key not in candidates:
                    candidates.append(p_key)
    best = None
    best_ts = ""
    for key in candidates:
        entry = previews.get(key)
        if not entry:
            continue
        if key == sid and best is None:
            best = entry
            best_ts = entry.get("updated_at") or ""
            continue
        ts = entry.get("updated_at") or ""
        if best is None or ts > best_ts:
            best = entry
            best_ts = ts
    return best


def _set_thread_preview(thread_id, text, kind=None):
    """Atomically set or clear a thread's status_preview under _WOLFEDEN_CONFIG_LOCK and broadcast SSE."""
    raw_tid = _validate_thread_id(thread_id)
    if not raw_tid:
        raise ValueError("invalid thread_id")
    if text is not None and not isinstance(text, str):
        raise ValueError("text must be a string")
    if kind is not None:
        if not isinstance(kind, str):
            raise ValueError("kind must be one of: %s" % ", ".join(ALLOWED_PREVIEW_KINDS))
        norm_kind = kind.strip().lower()
        if norm_kind not in ALLOWED_PREVIEW_KINDS:
            raise ValueError("kind must be one of: %s" % ", ".join(ALLOWED_PREVIEW_KINDS))
    else:
        norm_kind = "working"

    canonical_tid = _canonical_id_for_alias(raw_tid)
    known_aliases = _aliases_for_canonical(canonical_tid)
    cleaned_text = _sanitize_preview_text(text or "")

    with _WOLFEDEN_CONFIG_LOCK:
        cfg = _read_wolfeden_config()
        previews = _clean_status_previews(cfg.get("status_previews"))
        if not cleaned_text:
            previews.pop(canonical_tid, None)
            if raw_tid != canonical_tid:
                previews.pop(raw_tid, None)
            for alias_key in known_aliases:
                previews.pop(alias_key, None)
            result_entry = {"text": "", "kind": "", "updated_at": None}
        else:
            now_iso = _iso(_utcnow())
            entry = {"text": cleaned_text, "kind": norm_kind, "updated_at": now_iso}
            previews[canonical_tid] = entry
            if raw_tid != canonical_tid:
                previews.pop(raw_tid, None)
            for alias_key in known_aliases:
                previews.pop(alias_key, None)
            if len(previews) > 500:
                oldest_key = min(
                    (k for k in previews if k != canonical_tid),
                    key=lambda k: previews[k].get("updated_at") or "",
                )
                previews.pop(oldest_key, None)
            result_entry = entry
        _write_wolfeden_config({"status_previews": previews})

    payload = {
        "id": canonical_tid,
        "status_preview": result_entry["text"],
        "status_preview_kind": result_entry["kind"],
        "status_preview_updated_at": result_entry["updated_at"],
    }
    if raw_tid != canonical_tid:
        payload["alias_id"] = raw_tid
    _SIDEBAR_SSE_HUB.publish("preview", payload)
    if cleaned_text and norm_kind == "blocked":
        try:
            _escalate_blocked_child_to_parent(
                canonical_tid,
                cleaned_text,
                reason="preview_blocked",
                async_dispatch=True,
            )
        except Exception:
            pass
    return payload


# --- Fast Pup <-> Beta Blocked Escalation Hook -------------------------------------------------
_BLOCKED_ESCALATION_STATUSES = ("blocked", "needs_input")
_ESCALATION_RECENCY_SECONDS = 300.0
_ESCALATION_LOCK = threading.Lock()
_ESCALATION_DEDUPE = {}
_KNOWN_THREAD_STATUSES = {}


def _reset_escalation_state():
    """Clear dedupe + known-status caches (test isolation hook)."""
    with _ESCALATION_LOCK:
        _ESCALATION_DEDUPE.clear()
        _KNOWN_THREAD_STATUSES.clear()


def _resolve_parent_thread_id(child_meta):
    """Resolve a child thread's canonical parent thread id (or None)."""
    if not isinstance(child_meta, dict):
        return None
    self_ids = set()
    raw_id = str(child_meta.get("id") or "").strip()
    if raw_id:
        self_ids.add(raw_id)
        self_ids.add(_canonical_id_for_alias(raw_id))
    raw_run = str(child_meta.get("run_id") or "").strip()
    if raw_run:
        self_ids.add(raw_run)
        self_ids.add("harness:" + raw_run)
        self_ids.add(_canonical_id_for_alias("harness:" + raw_run))
    raw_sid = str(child_meta.get("session_id") or "").strip()
    if raw_sid:
        self_ids.add(raw_sid)
        self_ids.add("claude:" + raw_sid)
        self_ids.add(_canonical_id_for_alias("claude:" + raw_sid))
    for field in ("parent_id", "parent_session_id"):
        raw = child_meta.get(field)
        if not isinstance(raw, str):
            continue
        raw = raw.strip()
        if not raw or raw in self_ids:
            continue
        if ":" in raw:
            canon = _canonical_id_for_alias(raw)
        else:
            meta_path, _ = _find_harness_files(raw)
            if meta_path.is_file():
                canon = _canonical_id_for_alias("harness:" + raw)
            else:
                with _ALIAS_MAP_LOCK:
                    has_harness_alias = ("harness:" + raw) in _ALIAS_TO_CANONICAL
                    has_claude_alias = ("claude:" + raw) in _ALIAS_TO_CANONICAL
                if has_harness_alias:
                    canon = _canonical_id_for_alias("harness:" + raw)
                else:
                    prefixed = _canonical_id_for_alias("claude:" + raw)
                    if prefixed != ("claude:" + raw) or has_claude_alias:
                        canon = prefixed
                    else:
                        plain = _canonical_id_for_alias(raw)
                        canon = plain if plain != raw else ("claude:" + raw)
        if not canon or canon in self_ids:
            continue
        return canon
    return None


def _deliver_parent_escalation(parent_tid, message_text, event_payload=None):
    """Module-level delivery hook so tests can patch it and notify_parent_on_done can reuse it."""
    if DEMO_MODE:
        return (False, "demo mode")
    return _deliver_bridge_message_to_thread(parent_tid, message_text)


def _escalate_blocked_child_to_parent(child_id, summary="", *, reason="blocked", child_meta=None, async_dispatch=True):
    """Escalate a blocked child thread to its parent as a bridge message + SSE event."""
    canonical_tid = _canonical_id_for_alias(str(child_id or "").strip())
    if not canonical_tid:
        return None
    if child_meta is None:
        try:
            source, key = _decode_session_id(canonical_tid)
            child_meta, _items, _total = _session_items(source, key, 0)
        except (ValueError, LookupError, OSError):
            return None
    if not isinstance(child_meta, dict):
        return None
    parent_tid = _resolve_parent_thread_id(child_meta)
    if not parent_tid:
        return None

    summary_text = _sanitize_preview_text(
        summary or child_meta.get("blocker_summary") or child_meta.get("last_assistant_snippet") or ""
    )
    norm_reason = str(reason or "blocked").strip().lower()
    dedupe_key = (canonical_tid, norm_reason, summary_text)
    now_mono = time.monotonic()
    with _ESCALATION_LOCK:
        last_seen = _ESCALATION_DEDUPE.get(dedupe_key)
        if last_seen is not None and (now_mono - last_seen) < _ESCALATION_RECENCY_SECONDS:
            return {"escalated": False, "deduped": True, "parent_id": parent_tid}
        _ESCALATION_DEDUPE[dedupe_key] = now_mono
        if len(_ESCALATION_DEDUPE) > 500:
            cutoff = now_mono - _ESCALATION_RECENCY_SECONDS
            for k in [k for k, v in _ESCALATION_DEDUPE.items() if v < cutoff]:
                _ESCALATION_DEDUPE.pop(k, None)

    resume_hint = ""
    if child_meta.get("source") == "harness" and child_meta.get("session_id") and child_meta.get("run_id"):
        resume_hint = "howl run --resume %s --run-id %s" % (
            child_meta["session_id"],
            child_meta["run_id"],
        )

    event_payload = {
        "child_id": canonical_tid,
        "parent_id": parent_tid,
        "child_role": child_meta.get("role") or "pup",
        "child_title": child_meta.get("display_title") or child_meta.get("label") or canonical_tid,
        "reason": norm_reason,
        "summary": summary_text,
        "resume_hint": resume_hint,
        "timestamp": _iso(_utcnow()),
    }
    _SIDEBAR_SSE_HUB.publish("escalation", event_payload)

    lines = [
        "[Blocked Escalation] %s (%s, %s) is %s." % (
            event_payload["child_title"],
            event_payload["child_role"],
            canonical_tid,
            event_payload["reason"],
        )
    ]
    if summary_text:
        lines.append("Blocker: " + summary_text)
    if resume_hint:
        lines.append("Resume with: " + resume_hint)
    message_text = "\n".join(lines)

    if async_dispatch:
        def _run_dispatch():
            try:
                _deliver_parent_escalation(parent_tid, message_text, event_payload)
            except Exception:
                pass

        threading.Thread(target=_run_dispatch, name="wolfeden-escalate", daemon=True).start()
        return {"escalated": True, "deduped": False, "parent_id": parent_tid, "event": event_payload, "async": True}

    ok, err = _deliver_parent_escalation(parent_tid, message_text, event_payload)
    return {
        "escalated": True,
        "deduped": False,
        "parent_id": parent_tid,
        "event": event_payload,
        "delivered": bool(ok),
        "delivery_error": err or "",
    }


def _observe_blocked_status_transition(session_obj, prev_status=None, *, async_dispatch=True):
    """Escalate when a session object newly enters a blocked/needs_input status."""
    if not isinstance(session_obj, dict):
        return None
    cid = str(session_obj.get("id") or "").strip()
    if not cid:
        return None
    cur_status = str(session_obj.get("status") or "").strip().lower()
    with _ESCALATION_LOCK:
        recorded = _KNOWN_THREAD_STATUSES.get(cid)
        prior = str(prev_status).strip().lower() if prev_status is not None else recorded
        _KNOWN_THREAD_STATUSES[cid] = cur_status
        if len(_KNOWN_THREAD_STATUSES) > 2000:
            for k in list(_KNOWN_THREAD_STATUSES.keys())[:500]:
                _KNOWN_THREAD_STATUSES.pop(k, None)
    if cur_status not in _BLOCKED_ESCALATION_STATUSES:
        return None
    if prior in _BLOCKED_ESCALATION_STATUSES:
        return None
    if prior is None:
        dt = _parse_ts(session_obj.get("updated_at") or session_obj.get("finished_at"))
        if dt is None or (_utcnow() - dt).total_seconds() > _ESCALATION_RECENCY_SECONDS:
            return None
    summary = (
        session_obj.get("blocker_summary")
        or session_obj.get("status_preview")
        or session_obj.get("last_assistant_snippet")
        or ""
    )
    return _escalate_blocked_child_to_parent(
        cid,
        summary=summary,
        reason=cur_status,
        child_meta=session_obj,
        async_dispatch=async_dispatch,
    )


def _set_thread_title(thread_id, title):
    """Set one thread's custom title without clobbering titles written concurrently; returns the title or None."""
    tid = _validate_thread_id(thread_id)
    if not tid:
        return None
    with _WOLFEDEN_CONFIG_LOCK:
        titles = _read_wolfeden_config().get("custom_titles")
        titles = dict(titles) if isinstance(titles, dict) else {}
        titles[tid] = title
        cleaned = _clean_custom_titles(titles)
        if tid not in cleaned:
            return None
        _write_wolfeden_config({"custom_titles": cleaned})
        return cleaned[tid]


def _run_repo_update(apply=True, only_if_enabled=False, channel=None):
    global _UPDATE_STATUS
    if not UPDATE_SCRIPT.is_file():
        _UPDATE_STATUS = {"state": "error", "updated": False, "detail": "scripts/update.py not found"}
        return dict(_UPDATE_STATUS)
    ch = str(channel or _read_wolfeden_config().get("update_channel") or DEFAULT_UPDATE_CHANNEL).strip().lower()
    if ch not in ALLOWED_UPDATE_CHANNELS:
        ch = DEFAULT_UPDATE_CHANNEL
    with _UPDATE_LOCK:
        cmd = [sys.executable, str(UPDATE_SCRIPT), "--json", "--channel", ch, "--apply" if apply else "--check"]
        if only_if_enabled:
            cmd.append("--if-enabled")
        run_kw = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": 30}
        if os.name == "nt":
            # update.py is a console program: never let it flash a window.
            run_kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW)
        try:
            proc = subprocess.run(cmd, **run_kw)
            parsed = json.loads(proc.stdout.strip()) if proc.stdout and proc.stdout.strip() else None
            if isinstance(parsed, dict):
                _UPDATE_STATUS = parsed
            else:
                _UPDATE_STATUS = {
                    "state": "error",
                    "updated": False,
                    "detail": (proc.stderr or proc.stdout or "Updater returned invalid output").strip()[:200],
                }
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            _UPDATE_STATUS = {"state": "error", "updated": False, "detail": "Update check failed: %s" % exc}
        return dict(_UPDATE_STATUS)


def _auto_update_loop():
    time.sleep(5.0)
    while True:
        try:
            if _read_wolfeden_config().get("auto_update"):
                _run_repo_update(apply=True, only_if_enabled=True)
        except Exception:
            pass
        time.sleep(AUTO_UPDATE_INTERVAL_SECONDS)


def _start_auto_update_thread():
    t = threading.Thread(target=_auto_update_loop, name="wolfeden-auto-update", daemon=True)
    t.start()
    return t


_RECALL_LOCK = threading.Lock()
_RECALL_INDEX = None
_CRON_LOCK = threading.Lock()
_CRON_SCHEDULER = None
_JANITOR_LOCK = threading.RLock()
_JANITOR_SERVICE = None
_PR_MONITOR_LOCK = threading.RLock()
_PR_MONITOR = None
RECALL_REINDEX_INTERVAL_SECONDS = 300


def _get_recall_index():
    global _RECALL_INDEX
    with _RECALL_LOCK:
        target = _recall.default_db_path()
        if _RECALL_INDEX is None or _RECALL_INDEX.db_path != target:
            _RECALL_INDEX = _recall.RecallIndex(target)
        return _RECALL_INDEX


def _load_session_for_recall(sess):
    sid = str(sess.get("id") or "")
    source, key = _decode_session_id(sid)
    meta, items, _total = _session_items(source, key, 0)
    return meta, items


def _run_recall_reindex(force=False, max_sessions=400):
    idx = _get_recall_index()
    return idx.reindex_all(_list_sessions, _load_session_for_recall, force=bool(force), max_sessions=max_sessions)


def _recall_indexer_loop():
    time.sleep(6.0)
    while not _SHUTDOWN_EVENT.is_set():
        try:
            _run_recall_reindex(force=False, max_sessions=300)
        except Exception:
            pass
        _SHUTDOWN_EVENT.wait(RECALL_REINDEX_INTERVAL_SECONDS)


def _start_recall_indexer_thread():
    t = threading.Thread(target=_recall_indexer_loop, name="wolfeden-recall-indexer", daemon=True)
    t.start()
    return t


def _run_scheduled_action(sched, check_output):
    """Dispatch a triggered cron schedule action inside WolfeDen."""
    action_type = str(sched.get("action_type") or "run_pup").strip().lower()
    prompt = str(sched.get("rendered_prompt") or sched.get("prompt") or "").strip()
    cwd = str(sched.get("cwd") or "").strip() or _get_default_cwd()
    model = str(sched.get("model") or "deepseek").strip()
    if not _is_valid_run_model(model):
        model = "deepseek"
    name = str(sched.get("name") or "Scheduled job").strip()

    if action_type == "reply_thread":
        target_sid = str(sched.get("target_session_id") or "").strip()
        if not target_sid:
            return {"ok": False, "error": "target_session_id is required for reply_thread"}
        try:
            source, key = _decode_session_id(target_sid)
            meta, _items, _total = _session_items(source, key, 0)
            t_cwd = meta.get("cwd") or cwd
            if source == "harness":
                mp, _ = _find_harness_files(key)
                if mp.is_file():
                    _update_harness_meta_atomic(mp, {"updated_at": _iso(_utcnow())}, run_id=key)
            _WARM_POOL.send_turn(
                meta["id"],
                prompt,
                model=meta.get("model") or model,
                cwd=t_cwd,
                permission_mode=meta.get("permission_mode") or "acceptEdits",
                session_id=meta.get("session_id"),
                source=source,
                run_id=key if source == "harness" else None,
            )
            return {"ok": True, "session_id": meta["id"], "summary": "Posted scheduled update to thread"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # Default: launch a fresh isolated harness Pup run visible in WolfeDen.
    run_id = _new_run_id()
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    now = _iso(_utcnow())
    seed_meta = {
        "run_id": run_id,
        "label": f"[Cron] {name}",
        "role": "pup",
        "model": model,
        "requested_model": model,
        "resolved_model": _HARNESS_MODEL_MAP.get(model, model),
        "cwd": cwd,
        "permission_mode": "acceptEdits",
        "status": "running",
        "pid": None,
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "exit_code": None,
        "duration_s": None,
        "session_id": None,
        "usage": None,
        "schedule_id": sched.get("id"),
    }
    (RUNS_DIR / f"{run_id}.meta.json").write_text(json.dumps(seed_meta, indent=2) + "\n", encoding="utf-8")
    task_file = RUNS_DIR / f"{run_id}.prompt.txt"
    task_file.write_text(prompt, encoding="utf-8")
    try:
        _launch_worker(model, cwd, "acceptEdits", run_id, f"[Cron] {name}", task_file)
    except Exception as exc:
        seed_meta["status"] = "error"
        seed_meta["error"] = str(exc)
        seed_meta["finished_at"] = _iso(_utcnow())
        (RUNS_DIR / f"{run_id}.meta.json").write_text(json.dumps(seed_meta, indent=2) + "\n", encoding="utf-8")
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "run_id": run_id, "session_id": f"harness:{run_id}", "summary": f"Launched Pup ({model})"}


def _on_schedule_event(event_type, payload):
    try:
        _SIDEBAR_SSE_HUB.publish(event_type, payload)
    except Exception:
        pass


def _prune_janitor_memory_caches(dead_paths=None):
    """Janitor adapter: drop dead entries from the in-memory harness/session caches."""
    dead = {str(p) for p in (dead_paths or ()) if p}
    removed = 0
    with _HARNESS_FILE_CACHE_LOCK:
        for path_key in list(_harness_last_result_cache):
            if path_key in dead:
                del _harness_last_result_cache[path_key]
                removed += 1
                continue
            try:
                exists = pathlib.Path(path_key).is_file()
            except (OSError, ValueError):
                exists = False
            if not exists:
                del _harness_last_result_cache[path_key]
                removed += 1
    _invalidate_sessions_cache()
    return removed


def _list_beads_for_janitor(project_cwd):
    """Janitor adapter: open+closed beads for one project cwd, or None when unavailable."""
    try:
        client = _beads_store.BeadsClient(allowed_roots=[str(project_cwd)])
        res = client.list_beads(project_cwd)
        if isinstance(res, dict) and res.get("ok"):
            return res.get("beads")
        return None
    except Exception:
        return None


def _active_bg_task_ids_for_janitor():
    """Janitor adapter: ids of background tasks that are still running or starting."""
    if _BG_TASKS is None:
        return set()
    try:
        tasks = _BG_TASKS.list_tasks(caller={"kind": "human"})
        return {
            str(t.get("id") or "")
            for t in tasks
            if str(t.get("status") or "").lower() in ("running", "starting")
        }
    except Exception:
        return set()


def _active_provider_run_ids_for_janitor():
    """Janitor adapter: snapshot of the provider run ids currently in flight."""
    with _PARENT_WAKE_LOCK:
        return set(_ACTIVE_PROVIDER_RUNS)


def _get_janitor_service():
    """Lazily build the shared JanitorService, recreating it when the paths change."""
    global _JANITOR_SERVICE
    with _JANITOR_LOCK:
        cfg_target = _janitor.default_janitor_config_path()
        audit_target = _janitor.default_janitor_audit_path()
        if (
            _JANITOR_SERVICE is None
            or getattr(_JANITOR_SERVICE, "_config_path_override", None) != cfg_target
            or getattr(_JANITOR_SERVICE, "_audit_path_override", None) != audit_target
        ):
            _JANITOR_SERVICE = _janitor.JanitorService(
                config_path=cfg_target,
                audit_path=audit_target,
                adapters={
                    "list_sessions": _list_sessions,
                    "read_config": _read_wolfeden_config,
                    "write_config": _write_wolfeden_config,
                    "gc_archived_ids": _gc_archived_ids,
                    "set_threads_archived": _set_threads_archived,
                    "reconcile_harness_status": _reconcile_harness_status,
                    "find_harness_files": _find_harness_files,
                    "update_harness_meta_atomic": _update_harness_meta_atomic,
                    "pid_alive": _pid_alive,
                    "is_warm_busy": _WARM_POOL.is_busy,
                    "active_provider_run_ids": _active_provider_run_ids_for_janitor,
                    "prune_memory_caches": _prune_janitor_memory_caches,
                    "runs_dirs": _all_runs_dirs,
                    "config_dir": lambda: WOLFEDEN_CONFIG_PATH.parent,
                    "tasks_path": lambda: WOLFEDEN_TASKS_PATH,
                    "tasks_log_dir": _bg_tasks.default_tasks_log_dir,
                    "active_bg_task_ids": _active_bg_task_ids_for_janitor,
                    "councils_path": lambda: _council.COUNCILS_PATH,
                    "checkpoints_dir": _checkpoints.default_checkpoints_dir,
                    "load_projects_state": _projects.load_projects_state,
                    "load_den_lead": _projects.load_den_lead,
                    "projects_dir": lambda: _projects.PROJECTS_DIR,
                    "unread_inbox_count": _bridge.unread_inbox_count,
                    "list_beads_for_project": _list_beads_for_janitor,
                    "get_scheduler": _get_cron_scheduler,
                },
            )
        return _JANITOR_SERVICE


def _run_scheduled_janitor(sched):
    """Cron hook: one janitor tick, a human-readable summary and an SSE event."""
    try:
        res = _get_janitor_service().run_tick(dry_run=None, trigger="cron")
    except Exception as exc:
        res = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
    if not isinstance(res, dict):
        res = {"ok": False, "error": "janitor returned an unexpected result"}
    err = res.get("error")
    if str(res.get("status") or "") == "already_running":
        summary_str = "Janitor: a tick is already running"
    elif err and not isinstance(res.get("summary"), dict):
        summary_str = "Janitor failed: %s" % str(err)[:200]
    else:
        tally = res.get("summary") if isinstance(res.get("summary"), dict) else {}
        try:
            actions = int(tally.get("actions") or 0)
            skipped = int(tally.get("skipped") or 0)
        except (TypeError, ValueError):
            actions, skipped = 0, 0
        if res.get("dry_run"):
            summary_str = "Janitor (dry_run): %d actions, %d skipped" % (actions, skipped)
        else:
            summary_str = "Janitor: %d cleaned, %d skipped" % (actions, skipped)
        if err:
            summary_str = "%s (%s)" % (summary_str, str(err)[:120])
    try:
        _SIDEBAR_SSE_HUB.publish("janitor_run", {
            "run_id": res.get("run_id"),
            "dry_run": res.get("dry_run"),
            "summary": summary_str,
            "trigger": "cron",
        })
    except Exception:
        pass
    return {
        "ok": bool(res.get("ok")),
        "run_id": res.get("run_id"),
        "dry_run": res.get("dry_run"),
        "summary": summary_str,
        "error": err,
    }


def _get_cron_scheduler():
    global _CRON_SCHEDULER
    with _CRON_LOCK:
        target = _scheduler.default_schedules_path()
        if _CRON_SCHEDULER is None or _CRON_SCHEDULER.store_path != target:
            _CRON_SCHEDULER = _scheduler.CronScheduler(
                target,
                action_runner=_run_scheduled_action,
                janitor_runner=_run_scheduled_janitor,
                on_event=_on_schedule_event,
            )
            try:
                _janitor.ensure_janitor_schedule(_CRON_SCHEDULER, _get_janitor_service().get_config())
            except Exception:
                pass  # A bad janitor config must not brick the whole scheduler.
        return _CRON_SCHEDULER


def _wake_thread_for_pr_monitor(thread_id, message, meta=None):
    """Non-blocking PR-monitor wake: queue it for the thread instead of driving a turn inline."""
    meta = meta or {}
    event = str(meta.get("event") or "pr_update")
    repo = str(meta.get("repo") or "")
    pr_num = meta.get("pr_number") or 0
    head_sha = str(meta.get("head_sha") or "")
    item = {
        "child_id": "pr_monitor:%s#%s" % (repo, pr_num),
        "parent_id": thread_id,
        "turn_seq": 0,
        "finished_at": "%s:%s" % (event, head_sha or _iso(_utcnow())),
        "message": message,
        "sender": "pr_monitor",
        "status": meta.get("ci_state"),
    }
    return _enqueue_parent_callback(thread_id, item, attempt_drain=True)


def _on_pr_monitor_event(event_type, payload):
    try:
        _SIDEBAR_SSE_HUB.publish(event_type, payload)
    except Exception:
        pass


def _get_pr_monitor():
    global _PR_MONITOR
    with _PR_MONITOR_LOCK:
        target = _pr_monitor.default_pr_bindings_path()
        if _PR_MONITOR is None or _PR_MONITOR.store_path != target:
            old_monitor = _PR_MONITOR
            if old_monitor is not None:
                try:
                    old_monitor.stop(timeout=0.5)
                except Exception:
                    pass
            _PR_MONITOR = _pr_monitor.PRMonitor(
                target,
                wake_fn=_wake_thread_for_pr_monitor,
                on_event=_on_pr_monitor_event,
            )
        return _PR_MONITOR


_BG_TASKS_LOCK = threading.RLock()
_BG_TASKS = None
# Process identity for /api/health headers; main() refreshes both on every launch.
_SERVER_STARTED_AT = _iso(_utcnow())
_ACTIVE_SERVER = None
_SERVER_ARGV = None
_SERVER_LAUNCH_CWD = None
_RESTART_LOCK = threading.Lock()
_RESTART_IN_PROGRESS = False
# Signalled by the restart thread once it has either handed off to the
# replacement process (just before os._exit(0)) or given up. main() waits on it
# so the interpreter does not tear down mid-restart.
_RESTART_COMPLETE_EVENT = threading.Event()
# Grace period after spawning the replacement in which an immediate child crash
# is detected and the restart guards are released instead of exiting.
_RESTART_SPAWN_VERIFY_S = 0.25
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def _get_bg_tasks():
    """Lazily build the background-task manager for the current log dir."""
    global _BG_TASKS
    with _BG_TASKS_LOCK:
        target = _bg_tasks.default_tasks_log_dir()
        if _BG_TASKS is None or _BG_TASKS.log_dir != target:
            if _BG_TASKS is not None:
                try:
                    _BG_TASKS.shutdown_all()
                except Exception:
                    pass
            _BG_TASKS = _bg_tasks.BackgroundTaskManager(log_dir=target)
        return _BG_TASKS


def _collect_active_restart_runs():
    """Ids of sessions still running plus active oneshot bg tasks (restart guard)."""
    ids = []
    seen = set()

    def _add(val):
        val = str(val or "").strip()
        if val and val not in seen:
            seen.add(val)
            ids.append(val)

    try:
        sessions = _list_sessions(use_cache=False)
    except Exception:
        sessions = []
    for s in sessions or []:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "").strip()
        if not sid:
            continue
        try:
            busy = _is_session_busy(sid, s)
        except Exception:
            busy = False
        if str(s.get("status") or "").strip().lower() == "running" or busy:
            _add(sid)
    try:
        for tid in _get_bg_tasks().active_oneshot_ids():
            _add(tid)
    except Exception:
        pass
    return ids


def _resolve_restart_python_executable():
    """Interpreter used to relaunch the server, tolerant of a missing sys.executable.

    A frozen/bundled build can report a ``sys.executable`` that is not on disk;
    in that case fall back to whatever ``python3``/``python`` is on PATH.
    """
    exe = getattr(sys, "executable", None)
    if exe and os.path.exists(exe):
        return exe
    return shutil.which("python3") or shutil.which("python") or sys.executable


def _open_append_log(path):
    """Open a log file for true kernel-level atomic appends across child inheritance.

    On POSIX ``open(..., "ab")`` sets ``O_APPEND`` on the kernel file
    description, which survives inheritance. On Windows, CRT ``"ab"`` opens
    with ``FILE_WRITE_DATA`` and only seeks in user space, so a child that
    inherits the Win32 handle starts writing at the old EOF offset and can
    overwrite lines the parent wrote right before exiting. Opening with
    ``FILE_APPEND_DATA`` alone (without ``FILE_WRITE_DATA``) makes the Windows
    kernel append every write atomically at the live EOF.
    """
    if os.name == "nt":
        try:
            import ctypes
            import msvcrt

            file_append_data = 0x0004
            synchronize = 0x00100000
            file_share_all = 0x0001 | 0x0002 | 0x0004
            open_always = 4
            file_attribute_normal = 0x80
            invalid_handle = ctypes.c_void_p(-1).value

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateFileW.restype = ctypes.c_void_p
            kernel32.CreateFileW.argtypes = [
                ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                ctypes.c_void_p,
            ]
            kernel32.CloseHandle.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]

            handle = kernel32.CreateFileW(
                str(path),
                file_append_data | synchronize,
                file_share_all,
                None,
                open_always,
                file_attribute_normal,
                None,
            )
            if handle is None or handle == invalid_handle:
                err = ctypes.get_last_error()
                raise ctypes.WinError(err)
            try:
                fd = msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_APPEND)
            except OSError:
                kernel32.CloseHandle(handle)
                raise
            return os.fdopen(fd, "wb")
        except ImportError:
            pass
    return open(str(path), "ab")


def _open_restart_log_handles(log_dir=None):
    """Open the replacement process' stdout/stderr logs under ``~/.claude``.

    Returns ``(out_f, err_f, opened)`` where ``opened`` lists the file objects
    that must be closed after the spawn. The two handles are opened
    independently: if only one fails, only that one degrades to DEVNULL. The
    ``.err.log`` spelling matches ``launch-wolfeden.ps1`` and ``howl``.
    """
    target = pathlib.Path(log_dir) if log_dir is not None else (pathlib.Path.home() / ".claude")
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    opened = []
    handles = []
    for name in ("wolfeden-server.log", "wolfeden-server.err.log"):
        try:
            fh = _open_append_log(target / name)
        except OSError:
            fh = subprocess.DEVNULL
        else:
            opened.append(fh)
        handles.append(fh)
    return handles[0], handles[1], opened


def _spawn_restart_replacement(cmd, *, cwd, stdout, stderr):
    """Spawn the replacement server in its own process group.

    On Windows the child is put in a new process group with no console window.
    ``CREATE_BREAKAWAY_FROM_JOB`` is requested so the replacement escapes any
    Job Object this process was started inside (otherwise closing the job --
    or this process exiting -- would kill the replacement too). Some outer job
    objects forbid breakaway; that surfaces as a permission error, in which
    case we retry once without the flag.
    """
    if os.name != "nt":
        return subprocess.Popen(
            cmd,
            start_new_session=True,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            close_fds=True,
        )
    # CREATE_NO_WINDOW must not be combined with DETACHED_PROCESS (Windows
    # rejects the pair, and the detached flag is what flashes a console
    # window); the fresh process group plus redirected stdio already let the
    # replacement server outlive this one.
    base_flags = subprocess.CREATE_NEW_PROCESS_GROUP | getattr(
        subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW
    )
    breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", CREATE_BREAKAWAY_FROM_JOB)
    common_kw = {
        "cwd": cwd,
        "stdin": subprocess.DEVNULL,
        "stdout": stdout,
        "stderr": stderr,
        "close_fds": True,
    }
    try:
        return subprocess.Popen(cmd, creationflags=(base_flags | breakaway_flag), **common_kw)
    except OSError as exc:
        if (
            isinstance(exc, PermissionError)
            or getattr(exc, "winerror", None) == 5
            or getattr(exc, "errno", None) == errno.EACCES
        ):
            return subprocess.Popen(cmd, creationflags=base_flags, **common_kw)
        raise


def _execute_server_restart(*, drain_timeout_s=15.0, active_run_ids=None, force=False):
    """Drain the server, spawn a detached replacement process, then exit.

    Module-level and patchable so tests can mock it without killing the
    process. Runs on a timer thread: it stops every scheduler/monitor/pool,
    shuts the HTTP server down within ``drain_timeout_s``, spawns
    ``[python, server.py, *argv]`` detached with logs under ~/.claude, then
    exits via os._exit(0). On spawn failure the restart guards are released
    so the request can be retried.
    """
    global _RESTART_IN_PROGRESS
    argv = list(_SERVER_ARGV) if _SERVER_ARGV is not None else list(sys.argv[1:])
    script = str(pathlib.Path(__file__).resolve())
    cmd = [_resolve_restart_python_executable(), script, *argv]
    sys.stderr.write(
        "WolfeDen self-restart: old pid=%s cmd=%r active_runs=%r force=%s\n"
        % (os.getpid(), cmd, list(active_run_ids or []), bool(force))
    )
    sys.stderr.flush()
    if _ACTIVE_SERVER is not None:
        _SHUTDOWN_EVENT.set()
        try:
            if _BG_TASKS is not None:
                _BG_TASKS.shutdown_all()
        except Exception:
            pass
        try:
            if _CRON_SCHEDULER is not None:
                _CRON_SCHEDULER.stop()
        except Exception:
            pass
        try:
            if _PR_MONITOR is not None:
                _PR_MONITOR.stop()
        except Exception:
            pass
        try:
            _WARM_POOL.shutdown_all()
        except Exception:
            pass
        try:
            _SIDEBAR_SSE_HUB.shutdown()
        except Exception:
            pass
        try:
            _stop_ngrok()
        except Exception:
            pass
        srv = _ACTIVE_SERVER
        # shutdown() blocks until serve_forever returns; bound it so a stuck
        # handler thread cannot wedge the restart.
        drain_thread = threading.Thread(target=srv.shutdown, daemon=True)
        drain_thread.start()
        drain_thread.join(timeout=max(0.0, float(drain_timeout_s)))
        try:
            srv.server_close()
        except Exception:
            pass
    out_f, err_f, opened = _open_restart_log_handles()
    try:
        proc = _spawn_restart_replacement(
            cmd,
            cwd=(_SERVER_LAUNCH_CWD or str(ROOT)),
            stdout=out_f,
            stderr=err_f,
        )
    except OSError as exc:
        sys.stderr.write("WolfeDen restart failed to spawn replacement: %r\n" % (exc,))
        sys.stderr.flush()
        _RESTART_IN_PROGRESS = False
        try:
            _RESTART_LOCK.release()
        except RuntimeError:
            pass
        _RESTART_COMPLETE_EVENT.set()
        return
    finally:
        for fh in opened:
            try:
                fh.close()
            except Exception:
                pass
    # A replacement that dies within the grace period (bad interpreter, port
    # already taken, a rejected job object) must not silently exit 0: release
    # the restart guards and unblock main() so the failure is surfaced.
    verify_s = max(0.0, float(_RESTART_SPAWN_VERIFY_S))
    if verify_s > 0:
        time.sleep(verify_s)
    rc = proc.poll()
    if rc is not None:
        sys.stderr.write(
            "WolfeDen restart replacement exited immediately: pid=%s code=%r\n"
            % (getattr(proc, "pid", None), rc)
        )
        sys.stderr.flush()
        _RESTART_IN_PROGRESS = False
        try:
            _RESTART_LOCK.release()
        except RuntimeError:
            pass
        _RESTART_COMPLETE_EVENT.set()
        return
    sys.stderr.write(
        "WolfeDen self-restart: spawned replacement pid=%s\n" % (getattr(proc, "pid", None),)
    )
    sys.stderr.flush()
    os._exit(0)


def _schedule_server_restart(*, delay_s=0.4, drain_timeout_s=15.0, active_run_ids=None, force=False):
    """Fire ``_execute_server_restart`` on a timer after the SSE broadcast."""
    global _RESTART_IN_PROGRESS
    _RESTART_IN_PROGRESS = True
    _RESTART_COMPLETE_EVENT.clear()
    timer = threading.Timer(
        delay_s,
        _execute_server_restart,
        kwargs={
            "drain_timeout_s": float(drain_timeout_s),
            "active_run_ids": list(active_run_ids or []),
            "force": bool(force),
        },
    )
    # Deliberately non-daemon: srv.shutdown() makes main() return, and Python's
    # interpreter teardown only waits for non-daemon threads. A daemon timer
    # could be killed mid-restart, leaving no replacement process at all.
    timer.daemon = False
    timer.start()
    return timer


def _capture_turn_checkpoint_safe(session_id, cwd, prompt_preview=""):
    """Best-effort pre-turn Git plumbing checkpoint (never blocks or fails a turn)."""
    if DEMO_MODE or not session_id or not cwd:
        return None
    try:
        return _checkpoints.capture_checkpoint(session_id, cwd, prompt_preview=prompt_preview)
    except Exception:
        return None


def _get_default_cwd():
    """Resolve the default working directory from CLI, env, ~/.claude/wolfeden.json, or repo parent."""
    if DEFAULT_CWD_OVERRIDE:
        return str(pathlib.Path(DEFAULT_CWD_OVERRIDE).expanduser())
    env_cwd = os.environ.get("WOLFEDEN_DEFAULT_CWD", "").strip()
    if env_cwd:
        return str(pathlib.Path(env_cwd).expanduser())
    cfg = _read_wolfeden_config()
    if isinstance(cfg.get("default_cwd"), str) and cfg["default_cwd"].strip():
        return str(pathlib.Path(cfg["default_cwd"].strip()).expanduser())
    parent = ROOT.parent
    if parent.is_dir() and parent != parent.parent:
        return str(parent)
    return str(pathlib.Path.home())


def _clean_id_list(raw, limit=500):
    """Sanitize a list of session id strings, preserving order without duplicates.

    ``limit=None`` keeps every entry (archived_ids); a numeric limit truncates.
    """
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        val = item.strip()
        if not val or val in seen:
            continue
        seen.add(val)
        out.append(val)
        if limit is not None and len(out) >= limit:
            break
    return out


def _clean_model_aliases(raw):
    """Sanitize {packrun_key: ClaudeTier} mapping against DEFAULT_MODEL_ALIASES."""
    aliases = dict(DEFAULT_MODEL_ALIASES)
    if not isinstance(raw, dict):
        return aliases
    tier_by_low = {t.lower(): t for t in ALLOWED_CLAUDE_TIERS}
    for key, val in raw.items():
        if key not in DEFAULT_MODEL_ALIASES or not isinstance(val, str):
            continue
        norm = tier_by_low.get(val.strip().lower())
        if norm:
            aliases[key] = norm
    return aliases


def _clean_custom_titles(raw, limit=500):
    """Sanitize {session_id: custom_title} map stored in ~/.claude/wolfeden.json."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for raw_k, raw_v in raw.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            continue
        sid = raw_k.strip()
        title = " ".join(raw_v.split()).strip()[:80]
        if not sid or len(sid) > 240 or not title:
            continue
        out[sid] = title
        if len(out) >= limit:
            break
    return out


def _ngrok_binary():
    """Return path to ngrok executable if installed, else None."""
    found = shutil.which("ngrok")
    if found:
        return found
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("ProgramFiles", "")
        for cand in (
            pathlib.Path(local) / "Microsoft" / "WinGet" / "Links" / "ngrok.exe",
            pathlib.Path(local) / "ngrok" / "ngrok.exe",
            pathlib.Path(pf) / "ngrok" / "ngrok.exe",
        ):
            try:
                if cand.is_file():
                    return str(cand)
            except OSError:
                pass
    return None


def _clean_ngrok_domain(raw):
    val = str(raw or "").strip()
    val = re.sub(r"^https?://", "", val, flags=re.I)
    val = val.split("/", 1)[0].strip().lower()
    if not val:
        return ""
    if len(val) > 253 or not _NGROK_DOMAIN_RE.match(val):
        raise ValueError("invalid ngrok domain")
    return val


def _rotate_log_if_oversized(path, max_bytes=_NGROK_LOG_MAX_BYTES):
    """Rename an oversized log file to ``<name>.1`` so a long-lived ngrok log
    cannot grow without bound. Best-effort: never raises."""
    try:
        p = pathlib.Path(path)
        if p.exists() and p.stat().st_size > max_bytes:
            os.replace(str(p), str(p.with_name(p.name + ".1")))
    except OSError:
        pass


def _write_ngrok_pid(pid):
    """Record the ngrok PID so a later server run can clean up an orphan."""
    try:
        p = pathlib.Path(WOLFEDEN_NGROK_PID_PATH)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("%d" % int(pid), encoding="utf-8")
    except (OSError, TypeError, ValueError):
        pass


def _clear_ngrok_pid():
    try:
        p = pathlib.Path(WOLFEDEN_NGROK_PID_PATH)
        if p.exists():
            p.unlink()
    except OSError:
        pass


def _read_ngrok_pid_file():
    """The PID recorded at the last ngrok spawn, or None when absent/invalid."""
    try:
        raw = pathlib.Path(WOLFEDEN_NGROK_PID_PATH).read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    try:
        pid = int(raw)
    except ValueError:
        return None
    return pid if pid > 0 else None


def _process_is_ngrok(pid):
    """True/False when process inspection positively identifies the image;
    None when inspection is unavailable (the caller then decides)."""
    try:
        if os.name == "nt":
            script = (
                "Get-CimInstance Win32_Process -Filter \"ProcessId = %d\" | "
                "Select-Object -ExpandProperty Name" % int(pid)
            )
            res = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
            name = (res.stdout or "").strip().lower()
            if not name:
                return None
            return name.startswith("ngrok")
        try:
            with open("/proc/%d/cmdline" % int(pid), "rb") as fh:
                raw = fh.read().decode("utf-8", "replace")
        except OSError:
            raw = ""
        if raw:
            parts = [p for p in raw.split("\x00") if p]
            if parts:
                return "ngrok" in os.path.basename(parts[0]).lower()
        res = subprocess.run(
            ["ps", "-p", str(int(pid)), "-o", "comm="],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        )
        name = (res.stdout or "").strip().lower()
        if not name:
            return None
        return "ngrok" in os.path.basename(name)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _list_ngrok_processes():
    """[(pid, cmdline)] for every running ngrok process; [] when inspection is
    unavailable or fails (fail-soft: orphans are simply not found)."""
    out = []
    try:
        if os.name == "nt":
            script = (
                "Get-CimInstance Win32_Process -Filter \"Name LIKE 'ngrok%'\" | "
                "ForEach-Object { \"$($_.ProcessId)|$($_.CommandLine)\" }"
            )
            res = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
            for line in (res.stdout or "").splitlines():
                line = line.strip()
                if "|" not in line:
                    continue
                pid_s, cmdline = line.split("|", 1)
                try:
                    pid = int(pid_s.strip())
                except ValueError:
                    continue
                out.append((pid, cmdline.strip()))
        else:
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                pid = int(entry)
                if pid == os.getpid():
                    continue
                try:
                    with open("/proc/%s/cmdline" % entry, "rb") as fh:
                        raw = fh.read().decode("utf-8", "replace")
                except OSError:
                    continue
                parts = [p for p in raw.split("\x00") if p]
                if not parts or "ngrok" not in os.path.basename(parts[0]).lower():
                    continue
                out.append((pid, " ".join(parts)))
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    return out


def _find_orphaned_ngrok_pids(port, domain=""):
    """PIDs to terminate as orphans of previous server runs for this port/domain.

    Combines the PID saved at the last spawn (kept when alive unless inspection
    positively identifies a non-ngrok process, so a recycled PID is never
    harmed) with any running ngrok whose command line references our local port
    or reserved domain. Fails soft: inspection errors yield an empty set.
    """
    found = set()
    port_token = "127.0.0.1:%d" % int(port)
    domain_token = ("--url=https://" + str(domain)) if domain else ""

    saved = _read_ngrok_pid_file()
    if saved is not None and saved != os.getpid() and _pid_alive(saved):
        if _process_is_ngrok(saved) is not False:
            found.add(saved)

    for pid, cmdline in _list_ngrok_processes():
        if pid == os.getpid() or not cmdline:
            continue
        if port_token in cmdline or (domain_token and domain_token in cmdline):
            found.add(pid)
    return found


def _terminate_ngrok_pid(pid, timeout=2.0):
    """Terminate a PID (process tree on Windows), waiting up to ``timeout``
    seconds for exit. Never raises, even for a missing or already-dead PID."""
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return
    try:
        if not _pid_alive(pid):
            return
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
                creationflags=CREATE_NO_WINDOW,
            )
        else:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                return
        deadline = time.monotonic() + max(0.0, float(timeout))
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                break
            time.sleep(0.1)
        else:
            if os.name != "nt" and _pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        pass


def _cleanup_orphaned_ngrok(port, domain=""):
    """Terminate orphaned ngrok tunnels for this port/domain and drop a stale
    PID file. Every step fails soft, so server startup never dies in here."""
    for pid in sorted(_find_orphaned_ngrok_pids(port, domain)):
        if pid != os.getpid():
            _terminate_ngrok_pid(pid)
    _clear_ngrok_pid()


def _drain_ngrok_stdout(proc, log_path):
    """Copy ngrok's merged stdout/stderr to the log file line by line.

    Reading the pipe here (instead of letting it fill up unread) is what keeps
    a chatty ngrok from deadlocking the whole tunnel on Windows' 4KB pipe
    buffer. Recent lines are mirrored into ``_NGROK_RECENT_LINES`` so error
    extraction never has to touch ``proc.stdout``.
    """
    fh = None
    try:
        _rotate_log_if_oversized(log_path)
        p = pathlib.Path(log_path)
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        fh = open(str(p), "a", encoding="utf-8", errors="replace")
        stdout = getattr(proc, "stdout", None)
        if stdout is None:
            return
        for line in iter(stdout.readline, ""):
            try:
                fh.write(line)
                fh.flush()
            except (OSError, ValueError):
                break
            with _NGROK_LOCK:
                _NGROK_RECENT_LINES.append(line.rstrip("\r\n"))
    except (OSError, ValueError):
        pass
    finally:
        if fh is not None:
            try:
                fh.close()
            except (OSError, ValueError):
                pass
        try:
            if getattr(proc, "stdout", None) is not None:
                proc.stdout.close()
        except (OSError, ValueError):
            pass


def _extract_ngrok_error(returncode, recent_lines=None):
    """Best human-readable failure line from the recent ngrok output."""
    if recent_lines is None:
        with _NGROK_LOCK:
            recent_lines = list(_NGROK_RECENT_LINES)
    err_lines = [
        ln for ln in recent_lines
        if "ERROR:" in ln or "lvl=eror" in ln or "lvl=crit" in ln or "ERR_NGROK" in ln
    ]
    if err_lines:
        return err_lines[-1][:180]
    non_empty = [ln for ln in recent_lines if ln.strip()]
    if non_empty:
        return non_empty[-1][:180]
    return "ngrok exited with code %s" % returncode


def _is_permanent_ngrok_error(detail):
    """True when retrying cannot fix this failure (bad auth/domain/licence)."""
    low = str(detail or "").lower()
    return any(marker.lower() in low for marker in _NGROK_PERMANENT_ERROR_MARKERS)


def _spawn_ngrok_process(cmd, log_path=None):
    """Launch ngrok with a piped stdout drained to the log file, record its
    PID, and start the drain thread. Returns the Popen handle."""
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", CREATE_NO_WINDOW)
    proc = subprocess.Popen(cmd, **kwargs)
    _write_ngrok_pid(proc.pid)
    threading.Thread(
        target=_drain_ngrok_stdout,
        args=(proc, log_path or WOLFEDEN_NGROK_LOG_PATH),
        name="wolfeden-ngrok-drain",
        daemon=True,
    ).start()
    return proc


def _stop_ngrok():
    global _NGROK_PROC, _NGROK_STATUS, _NGROK_GENERATION
    with _NGROK_LOCK:
        # Bump the generation so any active watchdog loop retires itself.
        _NGROK_GENERATION += 1
        proc = _NGROK_PROC
        _NGROK_PROC = None
        _NGROK_STATUS = {"state": "stopped", "url": None, "detail": "Off"}
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except OSError:
            pass
    _clear_ngrok_pid()


atexit.register(_stop_ngrok)


def _poll_ngrok_tunnel(proc, port, expected_url):
    """Poll the ngrok inspect API for up to 12s waiting for the tunnel.

    Returns True when the tunnel became active (or the process is still alive
    with no error surfaced), False when ``proc`` exited first or was superseded.
    Never reads ``proc.stdout``: the drain thread owns the pipe and mirrors the
    recent lines into ``_NGROK_RECENT_LINES``.
    """
    global _NGROK_STATUS
    deadline = time.time() + 12.0
    while time.time() < deadline:
        with _NGROK_LOCK:
            if _NGROK_PROC is not proc:
                return False
        if proc.poll() is not None:
            msg = _extract_ngrok_error(proc.returncode)
            with _NGROK_LOCK:
                if _NGROK_PROC is proc:
                    _NGROK_STATUS = {"state": "error", "url": None, "detail": msg}
            return False
        try:
            with urllib.request.urlopen("http://127.0.0.1:4040/api/tunnels", timeout=1.2) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            for t in data.get("tunnels") or []:
                pub = t.get("public_url") or ""
                addr = str((t.get("config") or {}).get("addr") or "")
                if pub.startswith("https://") and (str(port) in addr or not addr):
                    with _NGROK_LOCK:
                        if _NGROK_PROC is proc:
                            _NGROK_STATUS = {"state": "running", "url": pub, "detail": "Tunnel active"}
                    return True
        except Exception:
            pass
        _SHUTDOWN_EVENT.wait(0.5)
    with _NGROK_LOCK:
        if _NGROK_PROC is proc and _NGROK_STATUS.get("state") == "starting":
            _NGROK_STATUS = {
                "state": "running" if expected_url else "starting",
                "url": expected_url,
                "detail": "Tunnel active" if expected_url else "Starting tunnel (check ngrok auth if unreachable)",
            }
    return True


def _watch_ngrok_loop(proc, cmd, port, expected_url, domain, generation):
    """Resilient watchdog for one ngrok process.

    Restarts with a backoff schedule on transient exits, stops retrying on a
    permanent error (bad authtoken/domain) or after ``_NGROK_MAX_FAST_FAILURES``
    fast failures, and retires quietly when a newer generation supersedes it or
    the server shuts down.
    """
    global _NGROK_PROC, _NGROK_STATUS
    consecutive_failures = 0
    started_at = time.monotonic()
    _poll_ngrok_tunnel(proc, port, expected_url)
    while not _SHUTDOWN_EVENT.is_set():
        with _NGROK_LOCK:
            if _NGROK_GENERATION != generation or _NGROK_PROC is not proc:
                return
        if _SHUTDOWN_EVENT.wait(1.0):
            return
        with _NGROK_LOCK:
            if _NGROK_GENERATION != generation or _NGROK_PROC is not proc:
                return
        if proc.poll() is None:
            if time.monotonic() - started_at >= _NGROK_HEALTHY_RESET_SECONDS:
                consecutive_failures = 0
            continue
        # ngrok exited: give the drain thread a beat to capture the final log
        # lines, then decide between a backed-off restart and giving up.
        _SHUTDOWN_EVENT.wait(0.1)
        msg = _extract_ngrok_error(proc.returncode)
        _clear_ngrok_pid()
        if _is_permanent_ngrok_error(msg):
            with _NGROK_LOCK:
                if _NGROK_PROC is proc:
                    _NGROK_STATUS = {"state": "error", "url": None, "detail": msg}
            return
        consecutive_failures += 1
        if consecutive_failures > _NGROK_MAX_FAST_FAILURES:
            with _NGROK_LOCK:
                if _NGROK_PROC is proc:
                    _NGROK_STATUS = {
                        "state": "error",
                        "url": None,
                        "detail": "%s (stopped after %d retries)" % (msg, _NGROK_MAX_FAST_FAILURES),
                    }
            return
        delay = _NGROK_BACKOFF_SCHEDULE[min(consecutive_failures - 1, len(_NGROK_BACKOFF_SCHEDULE) - 1)]
        with _NGROK_LOCK:
            if _NGROK_PROC is proc:
                _NGROK_STATUS = {
                    "state": "starting",
                    "url": expected_url,
                    "detail": "ngrok exited (%s); restarting in %.0fs..." % (msg[:120], delay),
                }
        if _SHUTDOWN_EVENT.wait(delay):
            return
        with _NGROK_LOCK:
            if _NGROK_GENERATION != generation or _NGROK_PROC is not proc:
                return
        _cleanup_orphaned_ngrok(port, domain)
        with _NGROK_LOCK:
            if _SHUTDOWN_EVENT.is_set() or _NGROK_GENERATION != generation or _NGROK_PROC is not proc:
                return
            _NGROK_RECENT_LINES.clear()
        try:
            new_proc = _spawn_ngrok_process(cmd)
        except OSError as exc:
            with _NGROK_LOCK:
                if _NGROK_GENERATION == generation and _NGROK_PROC is proc:
                    _NGROK_STATUS = {"state": "error", "url": None, "detail": "Failed to launch ngrok: %s" % exc}
            return
        with _NGROK_LOCK:
            if _SHUTDOWN_EVENT.is_set() or _NGROK_GENERATION != generation or _NGROK_PROC is not proc:
                abandoned = new_proc
            else:
                abandoned = None
                proc = new_proc
                _NGROK_PROC = proc
                _NGROK_STATUS = {"state": "starting", "url": expected_url, "detail": "Restarting ngrok tunnel..."}
        if abandoned is not None:
            try:
                if abandoned.poll() is None:
                    abandoned.terminate()
                    try:
                        abandoned.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        abandoned.kill()
            except OSError:
                pass
            if getattr(abandoned, "pid", None):
                _terminate_ngrok_pid(abandoned.pid, timeout=1.0)
            _clear_ngrok_pid()
            return
        started_at = time.monotonic()
        _poll_ngrok_tunnel(proc, port, expected_url)


def _start_ngrok(port, cfg):
    global _NGROK_PROC, _NGROK_STATUS, _NGROK_GENERATION
    _stop_ngrok()
    bin_path = _ngrok_binary()
    if not bin_path:
        with _NGROK_LOCK:
            _NGROK_STATUS = {
                "state": "error",
                "url": None,
                "detail": "ngrok not installed (run: winget install Ngrok.Ngrok)",
            }
        return dict(_NGROK_STATUS)

    try:
        domain = _clean_ngrok_domain(cfg.get("ngrok_domain") or "")
    except ValueError:
        domain = ""
    # Kill tunnels left behind by previous server runs before opening a new
    # one, otherwise a stale ngrok still holds the public URL and the local port.
    _cleanup_orphaned_ngrok(int(port), domain)
    oauth_prov = str(cfg.get("ngrok_oauth_provider") if cfg.get("ngrok_oauth_provider") is not None else "google").strip().lower()
    if oauth_prov not in ALLOWED_NGROK_OAUTH_PROVIDERS:
        oauth_prov = "google"
    oauth_email = str(cfg.get("ngrok_oauth_email") or "").strip()
    allow_unauth = bool(cfg.get("ngrok_allow_unauthenticated", False))

    if not allow_unauth and (not oauth_prov or not oauth_email):
        with _NGROK_LOCK:
            _NGROK_STATUS = {
                "state": "blocked",
                "url": ("https://" + domain) if domain else None,
                "detail": "Set an OAuth provider + allowed email (recommended) before opening a public tunnel",
            }
        return dict(_NGROK_STATUS)

    cmd = [bin_path, "http", "127.0.0.1:%d" % int(port), "--log=stdout"]
    expected_url = None
    if domain:
        expected_url = "https://" + domain
        cmd.append("--url=" + expected_url)
    if oauth_prov and oauth_email:
        cmd.extend(["--oauth=" + oauth_prov, "--oauth-allow-email=" + oauth_email])

    with _NGROK_LOCK:
        _NGROK_GENERATION += 1
        generation = _NGROK_GENERATION
        _NGROK_RECENT_LINES.clear()

    try:
        proc = _spawn_ngrok_process(cmd)
    except OSError as exc:
        with _NGROK_LOCK:
            _NGROK_STATUS = {"state": "error", "url": None, "detail": "Failed to launch ngrok: %s" % exc}
        return dict(_NGROK_STATUS)

    with _NGROK_LOCK:
        _NGROK_PROC = proc
        _NGROK_STATUS = {"state": "starting", "url": expected_url, "detail": "Starting ngrok tunnel..."}
    threading.Thread(
        target=_watch_ngrok_loop,
        args=(proc, cmd, int(port), expected_url, domain, generation),
        name="wolfeden-ngrok-watch",
        daemon=True,
    ).start()
    return dict(_NGROK_STATUS)


def _get_ngrok_status():
    bin_path = _ngrok_binary()
    with _NGROK_LOCK:
        proc = _NGROK_PROC
        st = dict(_NGROK_STATUS)
    if proc is not None and proc.poll() is not None and st.get("state") in ("starting", "running"):
        st = {"state": "error", "url": None, "detail": "ngrok exited (code %s)" % proc.returncode}
    st["installed"] = bool(bin_path)
    return st


def _auto_compact_config(cfg=None):
    """Return (enabled, threshold_pct) for in-place auto-compaction, clamped to 50..95."""
    if cfg is None:
        cfg = _read_wolfeden_config()
    enabled = bool(cfg.get("auto_compact_enabled", DEFAULT_AUTO_COMPACT_ENABLED))
    raw_thr = cfg.get("auto_compact_threshold_pct", DEFAULT_AUTO_COMPACT_THRESHOLD_PCT)
    if isinstance(raw_thr, bool):
        threshold = DEFAULT_AUTO_COMPACT_THRESHOLD_PCT
    else:
        try:
            threshold = max(50, min(95, int(raw_thr)))
        except (TypeError, ValueError):
            threshold = DEFAULT_AUTO_COMPACT_THRESHOLD_PCT
    return enabled, threshold


def _get_ui_config():
    cfg = _read_wolfeden_config()
    default_cwd = _get_default_cwd()
    recent_cwds = []
    seen = set()

    def add_cwd(raw):
        if not isinstance(raw, str) or not raw.strip():
            return
        norm = os.path.normpath(raw.strip())
        key = os.path.normcase(norm)
        if key in seen:
            return
        try:
            if not pathlib.Path(norm).is_dir():
                return
        except OSError:
            return
        seen.add(key)
        recent_cwds.append(norm)

    add_cwd(default_cwd)
    sessions = _list_sessions()
    for s in sessions:
        add_cwd(s.get("cwd"))
        if len(recent_cwds) >= 15:
            break
    raw_mode = cfg.get("model_display_mode")
    display_mode = raw_mode if raw_mode in ALLOWED_MODEL_DISPLAY_MODES else DEFAULT_MODEL_DISPLAY_MODE
    sg = _compute_spend_guard(cfg=cfg)
    oauth_prov = str(cfg.get("ngrok_oauth_provider") if cfg.get("ngrok_oauth_provider") is not None else "google").strip().lower()
    if oauth_prov not in ALLOWED_NGROK_OAUTH_PROVIDERS:
        oauth_prov = "google"
    try:
        ngrok_domain = _clean_ngrok_domain(cfg.get("ngrok_domain") or "")
    except ValueError:
        ngrok_domain = ""
    low_spend_on = bool(sg.get("effective_low_spend", False))
    maint_on = bool(low_spend_on and cfg.get("maintenance_mode", False))
    raw_ttl = cfg.get("warm_session_ttl_minutes", DEFAULT_WARM_IDLE_TTL_MINUTES)
    try:
        warm_ttl = max(0, min(180, int(raw_ttl)))
    except (TypeError, ValueError):
        warm_ttl = DEFAULT_WARM_IDLE_TTL_MINUTES
    raw_channel = str(cfg.get("update_channel") or DEFAULT_UPDATE_CHANNEL).strip().lower()
    if raw_channel not in ALLOWED_UPDATE_CHANNELS:
        raw_channel = DEFAULT_UPDATE_CHANNEL
    auto_compact_on, auto_compact_thr = _auto_compact_config(cfg)
    auto_rotate_on, auto_rotate_max_comp, auto_rotate_max_kids = _thread_rotation.get_auto_rotate_config(cfg)
    st_proj = _projects.load_projects_state()
    enriched_projects = _projects.enrich_projects(st_proj, sessions)
    return {
        "default_cwd": default_cwd,
        "recent_cwds": recent_cwds,
        "app_version": _read_app_version(),
        "update_channel": raw_channel,
        "auto_update": bool(cfg.get("auto_update", False)),
        "update_status": dict(_UPDATE_STATUS),
        "pinned_ids": _clean_id_list(cfg.get("pinned_ids")),
        "archived_ids": _clean_archived_ids(cfg.get("archived_ids")),
        "prefs_version": _read_prefs_version(cfg),
        "custom_titles": _clean_custom_titles(cfg.get("custom_titles")),
        "status_previews": _clean_status_previews(cfg.get("status_previews")),
        "auto_archive_pups": bool(cfg.get("auto_archive_pups", True)),
        "auto_archive_councils": bool(cfg.get("auto_archive_councils", False)),
        "warm_sessions_enabled": bool(cfg.get("warm_sessions_enabled", DEFAULT_WARM_SESSIONS_ENABLED)),
        "warm_session_ttl_minutes": warm_ttl,
        "warm_pool_count": _WARM_POOL.count(),
        "auto_compact_enabled": auto_compact_on,
        "auto_compact_threshold_pct": auto_compact_thr,
        "auto_rotate_enabled": auto_rotate_on,
        "auto_rotate_max_compactions": auto_rotate_max_comp,
        "auto_rotate_max_children": auto_rotate_max_kids,
        "low_spend_mode": low_spend_on,
        "low_spend_auto_switch": bool(cfg.get("low_spend_auto_switch", True)),
        "claude_daily_limit_usd": sg["daily_limit_usd"],
        "claude_weekly_limit_usd": sg["weekly_limit_usd"],
        "antigravity_weekly_limit_usd": sg.get("antigravity_weekly_limit_usd", _weekly_limit_for_platform("antigravity", cfg=cfg)[0]),
        "codex_weekly_limit_usd": sg.get("codex_weekly_limit_usd", _weekly_limit_for_platform("codex", cfg=cfg)[0]),
        "maintenance_mode": maint_on,
        "spend_guard": sg,
        "overload_guard_enabled": bool(cfg.get("overload_guard_enabled", DEFAULT_OVERLOAD_GUARD_ENABLED)),
        "overload_max_running": int(cfg.get("overload_max_running", DEFAULT_OVERLOAD_MAX_RUNNING) or DEFAULT_OVERLOAD_MAX_RUNNING),
        "overload_max_wip_tasks": int(cfg.get("overload_max_wip_tasks", DEFAULT_OVERLOAD_MAX_WIP_TASKS) or DEFAULT_OVERLOAD_MAX_WIP_TASKS),
        "overload_max_queued_tasks": int(cfg.get("overload_max_queued_tasks", DEFAULT_OVERLOAD_MAX_QUEUED_TASKS) or DEFAULT_OVERLOAD_MAX_QUEUED_TASKS),
        "overload_burst_10m": int(cfg.get("overload_burst_10m", DEFAULT_OVERLOAD_BURST_10M) or DEFAULT_OVERLOAD_BURST_10M),
        "overload_burn_rate_usd_hr": float(cfg.get("overload_burn_rate_usd_hr", DEFAULT_OVERLOAD_BURN_RATE_USD_HR) if cfg.get("overload_burn_rate_usd_hr") is not None else DEFAULT_OVERLOAD_BURN_RATE_USD_HR),
        "workload_guard": _compute_workload_guard(cfg=cfg, sessions=sessions, spend_guard=sg),
        "model_display_mode": display_mode,
        "model_aliases": _clean_model_aliases(cfg.get("model_aliases")),
        "routing_policy": _providers.sanitize_routing_policy(cfg.get("routing_policy")),
        "visible_thread_tags": _clean_visible_thread_tags(cfg.get("visible_thread_tags")),
        "pack_profiles": _providers.load_profiles_state(),
        "alphas": _council.list_alphas(),
        "projects": enriched_projects,
        "thread_projects": st_proj["thread_projects"],
        "den_lead": _enrich_den_lead(sessions=sessions),
        "ngrok_enabled": bool(cfg.get("ngrok_enabled", False)),
        "ngrok_domain": ngrok_domain,
        "ngrok_oauth_provider": oauth_prov,
        "ngrok_oauth_email": str(cfg.get("ngrok_oauth_email") or ""),
        "ngrok_allow_unauthenticated": bool(cfg.get("ngrok_allow_unauthenticated", False)),
        "ngrok_status": _get_ngrok_status(),
    }


_META_LOCKS_GUARD = threading.Lock()
_META_LOCKS = {}


def _meta_lock_for(run_id):
    """Return a per-run_id reentrant lock serializing harness meta.json read-modify-write transitions."""
    key = str(run_id or "").strip() or "_default"
    with _META_LOCKS_GUARD:
        lock = _META_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _META_LOCKS[key] = lock
        return lock


def _update_harness_meta_atomic(meta_path, updater_or_dict, run_id=None):
    """Atomically read-modify-write a harness .meta.json under its per-run_id RLock with a unique temp file."""
    mp = pathlib.Path(meta_path)
    if run_id is None:
        name = mp.name
        run_id = name[:-10] if name.endswith(".meta.json") else mp.stem
    with _meta_lock_for(run_id):
        cur = {}
        if mp.is_file():
            try:
                loaded = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    cur = loaded
            except (OSError, ValueError):
                cur = {}
        if callable(updater_or_dict):
            upd = updater_or_dict(dict(cur))
            if not isinstance(upd, dict):
                return cur
            upd_copy = dict(upd)
        else:
            upd_copy = dict(updater_or_dict or {})
        new_sid = upd_copy.get("session_id")
        prev_sid = cur.get("session_id")
        if new_sid and prev_sid and str(prev_sid) != str(new_sid):
            prior = [str(x) for x in (cur.get("prior_session_ids") or []) if x]
            if str(prev_sid) not in prior:
                prior.append(str(prev_sid))
            upd_copy["prior_session_ids"] = prior
        cur.update(upd_copy)
        mp.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=mp.name + ".", suffix=".tmp", dir=str(mp.parent))
        tmp_path = pathlib.Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(cur, indent=2, ensure_ascii=False) + "\n")
            os.replace(str(tmp_path), str(mp))
        except BaseException:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise
        _invalidate_sessions_cache()
        return cur


def _find_harness_files(run_id):
    for rdir in _all_runs_dirs():
        meta_path = rdir / ("%s.meta.json" % run_id)
        if meta_path.is_file():
            return meta_path, rdir / ("%s.events.jsonl" % run_id)
    return RUNS_DIR / ("%s.meta.json" % run_id), RUNS_DIR / ("%s.events.jsonl" % run_id)


DEFAULT_COUNCIL_TURN_TIMEOUT_S = 180
COUNCIL_READ_ONLY_TOOLS = ("Read", "Glob", "Grep")


def _invoke_alpha_turn(
    alpha_record,
    prompt,
    cwd,
    snapshot=None,
    on_event=None,
    stop_event=None,
    permission_mode="plan",
    timeout=DEFAULT_COUNCIL_TURN_TIMEOUT_S,
    allowed_tools=COUNCIL_READ_ONLY_TOOLS,
):
    """Invoke an Alpha turn inside a Council — strictly read-only and bounded by default."""
    raw_model = str((alpha_record or {}).get("model") or "claude-opus").strip() or "claude-opus"
    alias_norm = {
        "opus": "claude-opus",
        "sonnet": "claude-sonnet",
        "haiku": "claude-sonnet",
    }
    model = alias_norm.get(raw_model.lower(), raw_model)
    work_dir = cwd or _get_default_cwd()
    eff_mode = str(permission_mode or "plan").strip() or "plan"
    eff_timeout = DEFAULT_COUNCIL_TURN_TIMEOUT_S if (timeout is None or timeout <= 0) else timeout
    eff_tools = COUNCIL_READ_ONLY_TOOLS if allowed_tools is None else allowed_tools
    return _providers.run_provider_prompt(
        model=model,
        prompt=prompt,
        cwd=work_dir,
        effort="",
        permission_mode=eff_mode,
        timeout=eff_timeout,
        ephemeral=True,
        on_event=on_event,
        stop_event=stop_event,
        allowed_tools=eff_tools,
    )


def _match_alpha_token_in_text(text, handle, name=""):
    """True when ``handle`` or Alpha display ``name`` appears as a distinct token in ``text``."""
    raw = str(text or "").strip()
    if not raw:
        return False
    h = str(handle or "").strip().lstrip("@").lower()
    if h and re.search(r"(?:^|[^A-Za-z0-9_-])@?" + re.escape(h) + r"(?:$|[^A-Za-z0-9_-])", raw, re.IGNORECASE):
        return True
    nm = str(name or "").strip()
    if len(nm) >= 2 and re.search(r"(?:^|[^A-Za-z0-9_-])" + re.escape(nm) + r"(?:$|[^A-Za-z0-9_-])", raw, re.IGNORECASE):
        return True
    return False


def _resolve_thread_alpha_handle(meta):
    """Return the Alpha handle that owns ``meta`` (or ``''`` for non-Alpha threads like Betas/Pups)."""
    if not isinstance(meta, dict):
        return ""
    direct = str(meta.get("alpha_handle") or "").strip().lstrip("@").lower()
    if direct:
        return direct
    cand_ids = {str(meta.get("id") or "").strip()}
    for aid in (meta.get("alias_ids") or ()):
        if aid:
            cand_ids.add(str(aid).strip())
    cand_ids.discard("")
    if cand_ids:
        try:
            dl = _projects.load_den_lead() or {}
            dl_tid = str(dl.get("thread_id") or "").strip()
            dl_h = str(dl.get("alpha_handle") or "").strip().lstrip("@").lower()
            if dl_tid and dl_tid in cand_ids and dl_h:
                return dl_h
        except Exception:
            pass
        try:
            st_proj = _projects.load_projects_state() or {}
            for proj in (st_proj.get("projects") or ()):
                if not isinstance(proj, dict):
                    continue
                ltid = str(proj.get("lead_thread_id") or "").strip()
                lh = str(proj.get("lead_alpha_handle") or "").strip().lstrip("@").lower()
                if ltid and ltid in cand_ids and lh:
                    return lh
        except Exception:
            pass
    role = str(meta.get("role") or "").strip().lower()
    if role in ("beta", "pup"):
        return ""
    title_text = "%s %s" % (meta.get("display_title") or "", meta.get("label") or "")
    try:
        for a in _council.list_alphas():
            ah = str(a.get("handle") or "").strip().lower()
            if ah and _match_alpha_token_in_text(title_text, ah, a.get("name") or ""):
                return ah
    except Exception:
        pass
    if role in ("alpha", "den_lead"):
        m_low = str(meta.get("resolved_model") or meta.get("model") or "").lower()
        if "antigravity" in m_low or "gemini" in m_low:
            return "neon"
        if "codex" in m_low or "gpt-" in m_low:
            return "codex"
        if any(tok in m_low for tok in ("claude", "opus", "sonnet", "fable")):
            return "wolfe"
    return ""


def _resolve_caller_alpha_handle(caller):
    """Return the calling Alpha's handle when ``caller`` is an Alpha/Den Lead, else ``''``."""
    if not isinstance(caller, dict):
        return ""
    direct = str(caller.get("alpha_handle") or "").strip().lstrip("@").lower()
    if direct:
        return direct
    caller_tid = str(caller.get("thread_id") or "").strip()
    if not caller_tid:
        return ""
    try:
        dl = _projects.load_den_lead() or {}
        if str(dl.get("thread_id") or "").strip() == caller_tid:
            dl_h = str(dl.get("alpha_handle") or "").strip().lstrip("@").lower()
            if dl_h:
                return dl_h
    except Exception:
        pass
    try:
        st_proj = _projects.load_projects_state() or {}
        for proj in (st_proj.get("projects") or ()):
            if not isinstance(proj, dict):
                continue
            if str(proj.get("lead_thread_id") or "").strip() == caller_tid:
                lh = str(proj.get("lead_alpha_handle") or "").strip().lstrip("@").lower()
                if lh:
                    return lh
    except Exception:
        pass
    return ""


def _is_live_replyable_alpha_session(sess, archived_ids, exclude_ids):
    """Return True when ``sess`` is a live, replyable (non-archived, non-dead, non-IDE) thread."""
    if not isinstance(sess, dict):
        return False
    sid = str(sess.get("id") or "").strip()
    if not sid or sid in exclude_ids:
        return False
    aliases = [str(a).strip() for a in (sess.get("alias_ids") or ()) if a]
    if any(a in exclude_ids for a in aliases):
        return False
    if sess.get("archived") or sid in archived_ids or any(a in archived_ids for a in aliases):
        return False
    if str(sess.get("status") or "").lower() in _DEAD_SEAT_STATUSES:
        return False
    if str(sess.get("source") or "").lower() == "antigravity" or sid.startswith("antigravity:"):
        return False
    cwd = str(sess.get("cwd") or "").strip()
    if cwd and not pathlib.Path(cwd).is_dir():
        return False
    is_claude = str(sess.get("source") or "").lower() == "claude" or sid.startswith("claude:")
    if is_claude and not _ID_RE.match(str(sess.get("session_id") or "")):
        return False
    return True


def _find_live_alpha_thread(handle, *, project_id="", exclude_thread_id="", same_project_only=False, sessions=None):
    """Resolve an Alpha handle's live bound thread (Den Lead > project lead_thread_id > live Alpha session)."""
    target_h = str(handle or "").strip().lstrip("@").lower()
    if not target_h:
        return None
    excl = {str(exclude_thread_id or "").strip()}
    excl.discard("")
    try:
        archived_ids = set(_clean_archived_ids(_read_wolfeden_config().get("archived_ids")))
    except (OSError, ValueError):
        archived_ids = set()

    # 1. Den Lead config (den-lead.json), unless caller is restricted to a single project.
    if not (same_project_only and project_id):
        try:
            dl = _projects.load_den_lead() or {}
            if str(dl.get("alpha_handle") or "").strip().lstrip("@").lower() == target_h:
                dl_sess, _st = _find_live_den_lead_seat(dl)
                if dl_sess is not None and _is_live_replyable_alpha_session(dl_sess, archived_ids, excl):
                    return dl_sess
        except Exception:
            pass

    # 2. Project lead_thread_id bindings (same project first, then any project if allowed).
    try:
        st_proj = _projects.load_projects_state() or {}
        projs = [p for p in (st_proj.get("projects") or ()) if isinstance(p, dict)]
        tp_map = st_proj.get("thread_projects") or {}
    except Exception:
        projs = []
        tp_map = {}

    matching_projs = [
        p for p in projs
        if str(p.get("lead_alpha_handle") or "").strip().lstrip("@").lower() == target_h
    ]
    if project_id:
        matching_projs.sort(key=lambda p: 0 if p.get("id") == project_id else 1)
    for proj in matching_projs:
        if same_project_only and project_id and proj.get("id") != project_id:
            continue
        seat = _find_live_project_lead_seat(proj)
        if seat is not None and _is_live_replyable_alpha_session(seat, archived_ids, excl):
            return seat

    # 3. Live Alpha/Den Lead session matching alpha_handle or title/label.
    alpha_obj = None
    try:
        alpha_obj = _council.find_alpha(target_h)
    except Exception:
        alpha_obj = None
    alpha_name = str((alpha_obj or {}).get("name") or "").strip()

    sess_list = sessions if sessions is not None else _list_sessions()
    same_proj_match = None
    any_match = None
    for s in sess_list or ():
        if not _is_live_replyable_alpha_session(s, archived_ids, excl):
            continue
        if s.get("is_subagent"):
            continue
        role = str(s.get("role") or "").strip().lower()
        if role not in ("alpha", "den_lead"):
            continue
        s_handle = str(s.get("alpha_handle") or "").strip().lstrip("@").lower()
        title_text = "%s %s" % (s.get("display_title") or "", s.get("label") or "")
        if s_handle != target_h and not _match_alpha_token_in_text(title_text, target_h, alpha_name):
            continue
        s_pid = _resolve_session_project_id(s, thread_projects=tp_map) or ""
        if same_project_only and project_id and s_pid != project_id:
            continue
        if project_id and s_pid == project_id and same_proj_match is None:
            same_proj_match = s
            break
        if any_match is None:
            any_match = s
    return same_proj_match or any_match


def _deliver_mention_consult_to_live_thread(
    target_session,
    *,
    from_handle,
    to_handle,
    message,
    origin_thread_id="",
    origin_title="",
    caller_thread_id="",
):
    """Route a mention consult directly into a target Alpha's live thread with notify_when_idle callback."""
    target_tid = str((target_session or {}).get("id") or "").strip()
    if not target_tid:
        return {"ok": False, "error": "missing target thread id"}
    callback_target_id = str(caller_thread_id or origin_thread_id or "").strip()
    if callback_target_id == target_tid or callback_target_id.startswith("antigravity:"):
        callback_target_id = ""
    from_lbl = ("(at)%s" % from_handle) if from_handle else "origin thread"
    origin_note = origin_title or origin_thread_id or "origin thread"
    lines = [
        "[Mention Consult from %s | origin: %s]" % (from_lbl, origin_note),
        str(message or "").strip(),
    ]
    if callback_target_id:
        lines.append(
            "(Routed directly into your live thread to preserve context. Reply here — "
            "a summary of your response will be sent back to %s when this turn finishes.)"
            % callback_target_id
        )
    consult_prompt = "\n\n".join(lines)

    def _queue_for_when_idle():
        item = {
            "child_id": "consult:%s:%s" % (origin_thread_id or "human", uuid.uuid4().hex[:8]),
            "parent_id": target_tid,
            "turn_seq": 0,
            "finished_at": _iso(_utcnow()),
            "message": consult_prompt,
            "sender": "mention_consult",
            "callback_kind": "mention_consult",
            "register_idle_waiter_for": callback_target_id,
            "caller_thread_id": str(caller_thread_id or origin_thread_id or "").strip(),
        }
        _enqueue_parent_callback(target_tid, item, attempt_drain=True)
        return {
            "ok": True,
            "thread_id": target_tid,
            "queued": True,
            "notify_target_thread_id": callback_target_id,
        }

    if _is_session_busy(target_tid, target_session):
        return _queue_for_when_idle()

    ok, err = _deliver_bridge_message_to_thread(target_tid, consult_prompt)
    if ok:
        if callback_target_id:
            try:
                _session_ops.register_idle_waiter(
                    target_tid,
                    callback_target_id,
                    caller_thread_id=str(caller_thread_id or origin_thread_id or "").strip(),
                    turn_seq=0,
                )
            except Exception:
                pass
        return {
            "ok": True,
            "thread_id": target_tid,
            "queued": False,
            "notify_target_thread_id": callback_target_id,
        }
    err_low = str(err or "").lower()
    if "busy" in err_low or "already running" in err_low:
        return _queue_for_when_idle()
    return {"ok": False, "thread_id": target_tid, "error": str(err or "delivery failed")}


def _post_council_completion_summary(council_obj):
    """Post a concise completion summary back to the Council's originating thread, if any."""
    if DEMO_MODE or not isinstance(council_obj, dict):
        return {"posted": False, "reason": "disabled"}
    origin_tid = str(council_obj.get("origin_thread_id") or "").strip()
    if not origin_tid or origin_tid.startswith("antigravity:"):
        return {"posted": False, "reason": "no_origin"}
    cid = str(council_obj.get("id") or "").strip()
    status = str(council_obj.get("status") or "done").strip()
    topic = _clip(" ".join(str(council_obj.get("topic") or "").split()), 140)
    parts = [
        "%s ((at)%s)" % (p.get("name") or p.get("handle"), p.get("handle"))
        for p in (council_obj.get("participants") or ())
        if isinstance(p, dict) and p.get("handle")
    ]
    turns = [t for t in (council_obj.get("turns") or ()) if isinstance(t, dict)]
    alpha_turns = [t for t in turns if t.get("speaker_type") == "alpha"]
    summary_raw = str(council_obj.get("summary") or "").strip()
    if not summary_raw and alpha_turns:
        last_t = alpha_turns[-1]
        summary_raw = str(last_t.get("text") or last_t.get("error") or "").strip()
    summary_clip = _clip(" ".join(summary_raw.split()), 500) if summary_raw else "(no summary captured)"
    lines = [
        "[Council Finished] %s (%s, status: %s)" % (topic or "Council", cid or "council", status),
        "- Participants: %s" % (", ".join(parts) if parts else "unknown"),
        "- Turns: %d" % len(alpha_turns),
        "- Summary: %s" % summary_clip,
    ]
    item = {
        "child_id": "council:%s" % (cid or "unknown"),
        "parent_id": origin_tid,
        "turn_seq": len(turns),
        "finished_at": str(council_obj.get("finished_at") or _iso(_utcnow())),
        "message": "\n".join(lines),
        "sender": "council_summary",
        "callback_kind": "council_summary",
        "status": status,
    }
    res = _enqueue_parent_callback(origin_tid, item, attempt_drain=True)
    return {"posted": True, "origin_thread_id": origin_tid, "result": res}


# --- pricing, roles, smart titles & usage stats ----------------------------------------

# (input_per_1m, cache_read_per_1m, cache_write_per_1m, output_per_1m)
_MODEL_RATES = [
    ("gemini-4-neon", (3.0, 0.15, 3.0, 15.0), "Antigravity / OR", False, False),
    ("gemini-4-carbon", (2.0, 0.10, 2.0, 10.0), "Antigravity / OR", False, False),
    ("gemini-4-argon", (2.0, 0.10, 2.0, 10.0), "Antigravity / OR", False, False),
    ("gemini-4-hydrogen", (1.5, 0.075, 1.5, 7.5), "Antigravity / OR", False, False),
    ("gemini-2.5-pro", (1.25, 0.31, 1.25, 10.0), "Antigravity / OR", False, False),
    ("antigravity-pro", (3.0, 0.15, 3.0, 15.0), "Antigravity", False, False),
    ("antigravity-flash-lite", (1.5, 0.075, 1.5, 7.5), "Antigravity", False, False),
    ("antigravity", (2.0, 0.10, 2.0, 10.0), "Antigravity", False, False),
    ("gemini", (0.75, 0.075, 0.75, 3.75), "Antigravity / OR", False, False),
    ("gpt-6.2-astra", (8.0, 0.40, 8.0, 40.0), "Codex / OR", False, False),
    ("gpt-6-astra", (10.0, 1.0, 10.0, 50.0), "Codex / OR", False, False),
    ("gpt-6.2-sol", (2.0, 0.10, 2.0, 10.0), "Codex / OR", False, False),
    ("gpt-6.1-sol", (2.0, 0.10, 2.0, 10.0), "Codex / OR", False, False),
    ("gpt-6-sol", (2.0, 0.20, 2.0, 10.0), "Codex / OR", False, False),
    ("gpt-6.1-terra", (1.0, 0.05, 1.0, 5.0), "Codex / OR", False, False),
    ("gpt-6-luna", (0.10, 0.01, 0.10, 0.50), "Codex / OR", False, False),
    ("codex-gpt", (2.0, 0.10, 2.0, 10.0), "Codex", False, False),
    ("codex-mini", (0.10, 0.01, 0.10, 0.50), "Codex", False, False),
    ("gpt-5", (2.50, 0.625, 2.50, 10.0), "Codex / OR", False, False),
    ("deepseek", (0.05, 0.018, 0.05, 0.48), "OpenRouter", False, False),
    ("glm-5.3", (0.074, 0.02, 0.074, 0.24), "OpenRouter", False, False),
    ("glm-flash", (0.074, 0.02, 0.074, 0.24), "OpenRouter", False, False),
    ("glm-5.4", (1.40, 0.26, 1.40, 4.40), "OpenRouter", False, False),
    ("glm-pro", (1.40, 0.26, 1.40, 4.40), "OpenRouter", False, False),
    ("glm", (1.40, 0.26, 1.40, 4.40), "OpenRouter", False, False),
    ("basalt", (0.0, 0.0, 0.0, 0.0), "Local Basalt", True, False),
    ("qwen4-35b-a3b-nvfp4", (0.0, 0.0, 0.0, 0.0), "Local Basalt", True, False),
    ("qwen4", (0.0, 0.0, 0.0, 0.0), "Local GPU", True, False),
    ("vllm", (0.0, 0.0, 0.0, 0.0), "Local GPU", True, False),
    ("local-", (0.0, 0.0, 0.0, 0.0), "Local GPU", True, False),
    ("opus", (4.0, 0.20, 5.0, 20.0), "Claude Sub", False, True),
    ("fable", (8.0, 0.20, 10.0, 40.0), "Claude Sub", False, True),
    ("sonnet", (2.0, 0.10, 2.50, 10.0), "Claude Sub", False, True),
    ("haiku", (0.10, 0.01, 0.125, 0.50), "Claude Sub", False, True),
]


def _rate_for_model(model, resolved_model=None):
    text = ("%s %s" % (resolved_model or "", model or "")).lower()
    for needle, rates, provider, is_local, is_sub in _MODEL_RATES:
        if needle in text:
            return rates, provider, is_local, is_sub
    return (1.0, 0.10, 1.0, 3.0), "Other", False, False


def _short_model_label(model, resolved_model=None):
    raw = resolved_model or model or "unknown"
    text = str(raw)
    for prefix in ("OpenRouter/", "vLLM/", "vllm/", "basalt/", "Basalt/"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    if text.endswith("[1m]"):
        text = text[:-4]
    return text


def _compute_usage_stats(model, resolved_model, raw_usage, total_cost_override=None, sampled=False):
    del total_cost_override  # Claude CLI logs Anthropic prices for OpenRouter models; always compute from rate table.
    u = raw_usage if isinstance(raw_usage, dict) else {}
    inp = int(u.get("input_tokens") or 0)
    cw = int(u.get("cache_creation_input_tokens") or 0)
    cr = int(u.get("cache_read_input_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    total_in = inp + cw + cr
    total_tokens = total_in + out
    cache_hit_pct = round((cr / total_in) * 100.0, 1) if total_in > 0 else 0.0

    (r_in, r_cr, r_cw, r_out), provider, is_local, is_sub = _rate_for_model(model, resolved_model)
    if is_local:
        est_cost = 0.0
    else:
        est_cost = (inp * r_in + cr * r_cr + cw * r_cw + out * r_out) / 1_000_000.0

    return {
        "input_tokens": inp,
        "cache_read_tokens": cr,
        "cache_write_tokens": cw,
        "output_tokens": out,
        "total_tokens": total_tokens,
        "cache_hit_pct": cache_hit_pct,
        "est_cost_usd": round(est_cost, 4),
        "cost_is_sampled": bool(sampled),
        "provider": provider,
        "is_local": is_local,
        "is_subscription": is_sub,
    }


def _record_message_usage(records, obj):
    """Store latest/max token usage and fallback_credit flag per message id."""
    if obj.get("type") != "assistant":
        return
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return
    u = msg.get("usage")
    if not isinstance(u, dict):
        return
    mid = msg.get("id") or obj.get("uuid") or ("_%d" % len(records))
    inp = int(u.get("input_tokens") or 0)
    cw = int(u.get("cache_creation_input_tokens") or 0)
    cr = int(u.get("cache_read_input_tokens") or 0)
    out = int(u.get("output_tokens") or 0)
    is_overage = bool(u.get("fallback_credit"))
    ts = _parse_ts(obj.get("timestamp"))
    ts_epoch = ts.timestamp() if ts is not None else None
    prev = records.get(mid)
    if prev is None:
        records[mid] = (ts_epoch, inp, cw, cr, out, is_overage)
    else:
        p_ts, p_inp, p_cw, p_cr, p_out = prev[:5]
        p_ov = bool(prev[5]) if len(prev) >= 6 else False
        # Streaming chunks repeat the same message.id with increasing output_tokens; retain max counts.
        records[mid] = (
            ts_epoch if p_ts is None else p_ts,
            max(p_inp, inp),
            max(p_cw, cw),
            max(p_cr, cr),
            max(p_out, out),
            p_ov or is_overage,
        )


def _sum_usage_records(records, cutoff_epoch=None):
    """Sum usage tuples (ts_epoch, inp, cw, cr, out[, is_overage]), optionally filtering to ts >= cutoff_epoch."""
    acc = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}
    first_ts = None
    vals = records.values() if isinstance(records, dict) else records
    for rec in vals:
        ts_epoch, inp, cw, cr, out = rec[:5]
        if cutoff_epoch is not None and (ts_epoch is None or ts_epoch < cutoff_epoch):
            continue
        acc["input_tokens"] += inp
        acc["cache_creation_input_tokens"] += cw
        acc["cache_read_input_tokens"] += cr
        acc["output_tokens"] += out
        if ts_epoch is not None and (first_ts is None or ts_epoch < first_ts):
            first_ts = ts_epoch
    return acc, first_ts


def _sum_overage_records(records, cutoff_epoch=None):
    """Sum token counts and per-day breakdown for assistant messages flagged with fallback_credit."""
    acc = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}
    count = 0
    by_day = {}
    vals = records.values() if isinstance(records, dict) else records
    for rec in vals:
        if len(rec) < 6 or not rec[5]:
            continue
        ts_epoch, inp, cw, cr, out = rec[:5]
        if cutoff_epoch is not None and (ts_epoch is None or ts_epoch < cutoff_epoch):
            continue
        acc["input_tokens"] += inp
        acc["cache_creation_input_tokens"] += cw
        acc["cache_read_input_tokens"] += cr
        acc["output_tokens"] += out
        count += 1
        if ts_epoch is not None:
            day = datetime.datetime.fromtimestamp(ts_epoch, datetime.timezone.utc).strftime("%Y-%m-%d")
            d = by_day.setdefault(day, [0, 0, 0, 0, 0])
            d[0] += inp
            d[1] += cw
            d[2] += cr
            d[3] += out
            d[4] += 1
    return acc, count, by_day


def _group_usage_by_day(records, cutoff_epoch=None):
    """Group usage records into UTC YYYY-MM-DD token totals for daily trend charts."""
    by_day = {}
    vals = records.values() if isinstance(records, dict) else records
    for rec in vals:
        ts_epoch, inp, cw, cr, out = rec[:5]
        if ts_epoch is None:
            continue
        if cutoff_epoch is not None and ts_epoch < cutoff_epoch:
            continue
        day = datetime.datetime.fromtimestamp(ts_epoch, datetime.timezone.utc).strftime("%Y-%m-%d")
        d = by_day.get(day)
        if d is None:
            d = {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}
            by_day[day] = d
        d["input_tokens"] += inp
        d["cache_creation_input_tokens"] += cw
        d["cache_read_input_tokens"] += cr
        d["output_tokens"] += out
    return by_day


_harness_usage_cache = {}


def _context_window_for(model, resolved_model=None):
    """Return nominal context window size in tokens for a model identifier."""
    text = ("%s %s" % (resolved_model or "", model or "")).lower()
    if "basalt" in text or "qwen4-35b-a3b-nvfp4" in text:
        return 262_144
    if "qwen" in text or "vllm" in text:
        return 65_536
    if "[1m]" in text or "opus-5" in text or "sonnet-5" in text or "deepseek" in text or "glm-5.3" in text or text.strip() == "glm":
        return 1_000_000
    return 200_000


def _last_turn_context_tokens(records):
    """Return total context tokens from the latest recorded assistant turn."""
    vals = list(records.values() if isinstance(records, dict) else records)
    if not vals:
        return 0
    best = None
    best_key = None
    for idx, rec in enumerate(vals):
        ts_epoch = rec[0] if rec[0] is not None else -1.0
        key = (ts_epoch, idx)
        if best_key is None or key >= best_key:
            best_key = key
            best = rec
    if best is None:
        return 0
    return int(best[1]) + int(best[2]) + int(best[3]) + int(best[4])


def _attach_context_stats(stats, model, resolved_model, ctx_used):
    win = _context_window_for(model, resolved_model)
    used = max(0, int(ctx_used or 0))
    stats["context_used_tokens"] = used
    stats["context_window_tokens"] = win
    stats["context_pct"] = round((used / win) * 100.0, 1) if win > 0 and used > 0 else 0.0
    return stats


def _finite_pos_float(val):
    """Return val as a positive finite float, else None (bool is not a number here)."""
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f <= 0:
        return None
    return f


def _attach_tok_rate_stats(stats, meta_dict=None, event_timing=None):
    """Attach tok_per_sec to stats, preferring true generation timing over effective wall-clock.

    Never emits 0, NaN or Infinity: when no reliable timing signal exists, no key is set.
    """
    meta = meta_dict if isinstance(meta_dict, dict) else {}
    usage_wrap = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    sources = (
        meta,
        usage_wrap,
        usage_wrap.get("usage") if isinstance(usage_wrap.get("usage"), dict) else None,
        meta.get("timings") if isinstance(meta.get("timings"), dict) else None,
        usage_wrap.get("timings") if isinstance(usage_wrap.get("timings"), dict) else None,
        event_timing if isinstance(event_timing, dict) else None,
    )

    def first_positive(keys):
        for src in sources:
            if not isinstance(src, dict):
                continue
            for key in keys:
                val = _finite_pos_float(src.get(key))
                if val is not None:
                    return val
        return None

    def first_true_duration_s():
        for src in sources:
            if not isinstance(src, dict):
                continue
            for key in ("gen_duration_s", "generation_s", "eval_duration_s"):
                val = _finite_pos_float(src.get(key))
                if val is not None:
                    return val
            for key in ("gen_duration_ms", "generation_ms", "predicted_ms"):
                val = _finite_pos_float(src.get(key))
                if val is not None:
                    return val / 1000.0
            val = _finite_pos_float(src.get("eval_duration"))
            if val is not None:
                return val / 1e9
        return None

    def gen_token_count():
        for src in sources:
            if not isinstance(src, dict):
                continue
            for key in ("eval_count", "predicted_n"):
                raw = src.get(key)
                if raw is None or isinstance(raw, bool):
                    continue
                try:
                    n = int(raw)
                except (TypeError, ValueError):
                    continue
                if n > 0:
                    return n
        return int(stats.get("output_tokens") or 0)

    # 1. Explicit generation rate reported by the provider.
    rate = first_positive(("tok_per_sec", "tokens_per_second", "predicted_per_second"))
    if rate is not None and rate >= 0.05:
        rounded = round(rate, 2)
        if rounded >= 0.05:
            stats["tok_per_sec"] = rounded
            stats["tok_per_sec_source"] = "generation"
            gen_s = first_true_duration_s()
            if gen_s is not None:
                stats["gen_duration_s"] = round(gen_s, 3)
            return stats

    output_tokens = int(stats.get("output_tokens") or 0)

    # 2. True generation duration (eval/prediction time only).
    gen_s = first_true_duration_s()
    if gen_s is not None:
        tokens = gen_token_count()
        if tokens > 0 and gen_s >= 0.2:
            gen_rate = tokens / gen_s
            if math.isfinite(gen_rate) and gen_rate >= 0.05:
                rounded = round(gen_rate, 2)
                if rounded >= 0.05:
                    stats["gen_duration_s"] = round(gen_s, 3)
                    stats["tok_per_sec"] = rounded
                    stats["tok_per_sec_source"] = "generation"
                    return stats

    # 3. API-reported generation duration (excludes local queueing/transport).
    # Prefer cumulative event_timing api_duration_s. A single-turn
    # meta.usage.duration_api_ms wildly inflates tok/s on multi-turn sessions and
    # in-flight turns, so it is only consulted for single-turn runs.
    api_s = None
    _active_turn = isinstance(event_timing, dict) and bool(event_timing.get("active_turn"))
    if not _active_turn:
        if isinstance(event_timing, dict):
            api_s = _finite_pos_float(event_timing.get("api_duration_s"))
        if api_s is None:
            _multi_turn = isinstance(event_timing, dict) and int(event_timing.get("result_count") or 0) > 1
            if not _multi_turn:
                api_ms = first_positive(("duration_api_ms",))
                api_s = api_ms / 1000.0 if api_ms is not None else first_positive(("api_duration_s",))
    if api_s is not None and output_tokens > 0 and api_s >= 0.2:
        api_rate = output_tokens / api_s
        if math.isfinite(api_rate) and api_rate >= 0.05:
            rounded = round(api_rate, 2)
            if rounded >= 0.05:
                stats["gen_duration_s"] = round(api_s, 3)
                stats["api_duration_s"] = round(api_s, 3)
                stats["tok_per_sec"] = rounded
                stats["tok_per_sec_source"] = "api_generation"
                return stats

    # 4. Effective wall-clock fallback across the whole call.
    # Prefer cumulative event_timing duration_s over single-turn meta/usage durations.
    dur_s = None
    if isinstance(event_timing, dict):
        dur_s = _finite_pos_float(event_timing.get("duration_s"))
    if dur_s is None:
        dur_s = _finite_pos_float(meta.get("duration_s"))
    if dur_s is None:
        dur_ms = _finite_pos_float(usage_wrap.get("duration_ms"))
        if dur_ms is not None:
            dur_s = dur_ms / 1000.0
    if dur_s is not None and output_tokens > 0 and dur_s >= 0.2:
        eff_rate = output_tokens / dur_s
        if math.isfinite(eff_rate) and eff_rate >= 0.05:
            rounded = round(eff_rate, 2)
            if rounded >= 0.05:
                stats["effective_duration_s"] = round(dur_s, 3)
                stats["tok_per_sec"] = rounded
                stats["tok_per_sec_source"] = "effective"
                return stats

    return stats


_HARNESS_FILE_CACHE_LOCK = threading.Lock()
_harness_context_cache = {}
_harness_actual_model_cache = {}
_harness_snippet_cache = {}
_HARNESS_ACTUAL_MODEL_TAIL_BYTES = 262144
HARNESS_SNIPPET_TAIL_BYTES = 65536
_harness_last_result_cache = {}


def _harness_last_turn_result(events_path):
    """Return ``(last_result_event, has_open_turn, events_mtime)`` for a run's .events.jsonl tail.

    ``last_result_event`` is the most recent ``result`` event (or None when the newest
    turn has not produced one yet, or no events file exists). ``has_open_turn`` is True
    when the tail ends with a user prompt / init event, meaning a turn is in flight.
    Cached by (mtime_ns, size) like the other harness tail readers.
    """
    if events_path is None:
        return (None, False, None)
    try:
        stat = pathlib.Path(events_path).stat()
    except OSError:
        return (None, False, None)
    if stat.st_size == 0:
        return (None, False, None)
    key = (stat.st_mtime_ns, stat.st_size)
    path_key = str(events_path)
    with _HARNESS_FILE_CACHE_LOCK:
        cached = _harness_last_result_cache.get(path_key)
        if cached is not None and cached[0] == key:
            return cached[1]
    try:
        tail = _tail_bytes(events_path, HARNESS_SNIPPET_TAIL_BYTES)
    except OSError:
        return (None, False, None)
    last_result = None
    has_open_turn = False
    for obj in _iter_json_lines(tail):
        if not isinstance(obj, dict):
            continue
        etype = str(obj.get("type") or "")
        if etype == "harness_user" or (etype == "system" and str(obj.get("subtype") or "") == "init"):
            last_result = None
            has_open_turn = True
        elif etype == "result":
            subtype = str(obj.get("subtype") or "").strip().lower()
            last_result = {"subtype": subtype, "is_error": bool(obj.get("is_error"))}
            has_open_turn = False
    result = (dict(last_result) if last_result else None, has_open_turn, stat.st_mtime)
    with _HARNESS_FILE_CACHE_LOCK:
        _harness_last_result_cache[path_key] = (key, result)
    return result


def _harness_context_tokens(events_path):
    """Read tail of a harness .events.jsonl in chronological file order to estimate current turn context size."""
    try:
        stat = pathlib.Path(events_path).stat()
    except OSError:
        return None
    key = (stat.st_mtime_ns, stat.st_size)
    path_key = str(events_path)
    with _HARNESS_FILE_CACHE_LOCK:
        cached = _harness_context_cache.get(path_key)
        if cached is not None and cached[0] == key:
            return cached[1]
    file_size = stat.st_size
    result = None
    for max_bytes in (65536, 524288):
        try:
            tail = _tail_bytes(events_path, max_bytes)
        except OSError:
            return None
        records = {}
        saw_compaction = False
        for obj in _iter_json_lines(tail):
            if obj.get("type") == "harness_compaction":
                records.clear()
                saw_compaction = True
                continue
            if obj.get("type") == "harness_rotation" and obj.get("direction") == "started":
                records.clear()
                saw_compaction = True
                continue
            _record_message_usage(records, obj)
        if records:
            last = next(reversed(records.values()))
            result = int(last[1]) + int(last[2]) + int(last[3]) + int(last[4])
            break
        if saw_compaction:
            result = 0
            break
        if file_size <= max_bytes:
            break
    with _HARNESS_FILE_CACHE_LOCK:
        _harness_context_cache[path_key] = (key, result)
    return result


def _assistant_text_of(message):
    """Extract plain assistant reply text from a Claude/harness message dict (ignoring thinking/tool blocks)."""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                val = block.get("text")
                if isinstance(val, str) and val.strip():
                    parts.append(val)
        return "\n".join(parts)
    return ""


def _harness_last_assistant_snippet(events_path):
    """Return a cached 1-line plain-text snippet of the last assistant reply in a harness .events.jsonl."""
    try:
        stat = events_path.stat()
    except OSError:
        return ""
    key = (stat.st_mtime_ns, stat.st_size)
    cached = _harness_snippet_cache.get(str(events_path))
    if cached and cached[0] == key:
        return cached[1]
    try:
        raw = _tail_bytes(events_path, HARNESS_SNIPPET_TAIL_BYTES)
    except OSError:
        return ""
    last_text = ""
    for obj in _iter_json_lines(raw):
        t = obj.get("type")
        if t == "assistant" and isinstance(obj.get("message"), dict):
            msg_txt = _assistant_text_of(obj["message"])
            if msg_txt and msg_txt.strip():
                last_text = msg_txt
        elif t == "result":
            res_txt = _coerce_text(obj.get("result") or "")
            if res_txt and res_txt.strip():
                last_text = res_txt
    snippet = _extract_assistant_snippet(last_text)
    _harness_snippet_cache[str(events_path)] = (key, snippet)
    return snippet


def _scan_actual_model_bytes(raw):
    actual = None
    for obj in _iter_json_lines(raw):
        if obj.get("type") == "assistant":
            msg = obj.get("message")
            if isinstance(msg, dict):
                m = str(msg.get("model") or "").strip()
                if m and m != "<synthetic>":
                    actual = m
    return actual


def _harness_actual_model(events_path):
    """Return the latest real backend message.model recorded in a harness .events.jsonl."""
    try:
        stat = events_path.stat()
    except OSError:
        return None
    key = (stat.st_mtime_ns, stat.st_size)
    path_key = str(events_path)
    with _HARNESS_FILE_CACHE_LOCK:
        cached = _harness_actual_model_cache.get(path_key)
        if cached is not None and cached[0] == key:
            return cached[1]
    actual = None
    try:
        tail = _tail_bytes(events_path, _HARNESS_ACTUAL_MODEL_TAIL_BYTES)
    except OSError:
        return None
    actual = _scan_actual_model_bytes(tail)
    if actual is None and stat.st_size > _HARNESS_ACTUAL_MODEL_TAIL_BYTES:
        try:
            raw = events_path.read_bytes()
        except OSError:
            return None
        actual = _scan_actual_model_bytes(raw)
    with _HARNESS_FILE_CACHE_LOCK:
        _harness_actual_model_cache[path_key] = (key, actual)
    return actual


def _normalize_model_slug(raw):
    text = str(raw or "").strip().lower()
    for prefix in ("openrouter/", "vllm/", "anthropic/", "basalt/"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    if "/" in text:
        text = text.split("/", 1)[1]
    if text.endswith("[1m]"):
        text = text[:-4]
    text = re.sub(r"-(?:low|medium|high|xhigh)$", "", text)
    return text


def _models_match(requested_or_resolved, actual_model, requested_alias=""):
    if not actual_model:
        return True
    act = _normalize_model_slug(actual_model)
    req = _normalize_model_slug(requested_or_resolved)
    alias = _normalize_model_slug(requested_alias)
    if not act or (not req and not alias):
        return True
    if act == req or act == alias:
        return True
    for tier in ("fable", "opus", "sonnet", "haiku"):
        if f"claude-{tier}" in act and (f"claude-{tier}" in req or f"claude-{tier}" in alias):
            return True
    # Note: antigravity-flash previously resolved to gemini-4-argon in OpenRouter vs gemini-4-hydrogen in agy CLI.
    if alias == "antigravity-pro" and "gemini-4-neon" in act:
        return True
    if alias == "antigravity-carbon" and "gemini-4-carbon" in act:
        return True
    if alias in ("antigravity-flash", "antigravity-flash-lite") and ("gemini-4-hydrogen" in act or "gemini-4-argon" in act):
        return True
    if alias == "local-basalt" and ("qwen4-35b-a3b" in act or "basalt" in act):
        return True
    return False


def _is_non_anthropic_ccr_model(model_str):
    """True when a model id is an OpenRouter/local CCR target rather than a native Claude model."""
    low = str(model_str or "").strip().lower()
    if not low:
        return False
    if low.startswith("openrouter/"):
        return True
    if low in ("deepseek", "glm", "glm-pro"):
        return True
    if low.startswith(("deepseek/", "deepseek-", "z-ai/", "glm-", "glm/")):
        return True
    if "/" in low and not low.startswith(("anthropic/", "vllm/", "basalt/")):
        return True
    return False


def _provider_for_session(session):
    """Canonical provider id for a session dict, with stats-based repairs for CCR/local runs."""
    if not isinstance(session, dict):
        return "claude"
    prov = _providers.provider_for_model(
        session.get("actual_model") or session.get("model"),
        session.get("resolved_model") or session.get("model"),
    )
    if prov == "claude":
        stats = session.get("stats") if isinstance(session.get("stats"), dict) else {}
        sp = str(stats.get("provider") or "").strip().lower()
        if "openrouter" in sp:
            return "openrouter"
        if "basalt" in sp:
            return "local-basalt"
        if sp in ("local gpu", "local", "vllm", "local vllm") or stats.get("is_local"):
            return "local-vllm"
    return prov


def _session_billing_info(entry, meta_dict=None):
    """Return canonical (billing_source, billing_label) for any session card."""
    md = meta_dict if isinstance(meta_dict, dict) else {}
    src = str(entry.get("source") or md.get("source") or "").lower()
    actual = str(entry.get("actual_model") or md.get("actual_model") or "").strip()
    model = str(entry.get("model") or md.get("model") or "").strip()
    resolved = str(entry.get("resolved_model") or md.get("resolved_model") or "").strip()
    transport = str(entry.get("transport") or md.get("transport") or "").lower()
    explicit_src = str(md.get("billing_source") or entry.get("billing_source") or "").strip().lower()
    uses_claude_credits = bool(
        entry.get("has_fallback_credit")
        or explicit_src == "claude_api"
        or bool(os.environ.get("ANTHROPIC_API_KEY"))
    )
    stats = entry.get("stats") if isinstance(entry.get("stats"), dict) else {}
    stats_provider = str(stats.get("provider") or "").strip().lower()

    # Runtime ground-truth check overrides stale static metadata if actual_model reveals OpenRouter or Local.
    eff_low = (actual or resolved or model).lower()
    if eff_low.startswith("openrouter/"):
        return "openrouter_api", "OpenRouter API"
    if (
        "basalt" in eff_low
        or "qwen4-35b-a3b-nvfp4" in eff_low
        or model.lower() == "local-basalt"
        or "basalt" in resolved.lower()
        or "basalt" in stats_provider
    ):
        return "local", "Local Basalt ($0)"
    if (
        any(tok in eff_low for tok in ("vllm", "local-"))
        or ("qwen" in eff_low and "/" not in eff_low)
        or transport == "local_http"
        or bool(stats.get("is_local"))
        or stats_provider in ("local gpu", "local", "vllm", "local vllm")
    ):
        return "local", "Local · $0"
    if actual and _is_non_anthropic_ccr_model(actual):
        return "openrouter_api", "OpenRouter API"

    if src == "antigravity" or transport in ("agy_cli", "sdk"):
        return "plan", "Antigravity Plan"
    if transport == "codex_cli":
        return "plan", "Codex Plan"
    if src == "claude" or transport == "claude_cli":
        if _is_non_anthropic_ccr_model(eff_low) or stats_provider in ("openrouter", "antigravity / or", "codex / or"):
            return "openrouter_api", "OpenRouter API"
        return ("claude_api", "Claude API") if uses_claude_credits else ("plan", "Claude Plan")
    if explicit_src == "openrouter_api":
        return "openrouter_api", "OpenRouter API"
    if explicit_src == "plan":
        if "antigravity" in model.lower() or "gemini" in eff_low:
            return "plan", "Antigravity Plan"
        if "codex" in model.lower() or "gpt-" in eff_low:
            return "plan", "Codex Plan"
        return ("claude_api", "Claude API") if uses_claude_credits else ("plan", "Claude Plan")
    if eff_low.startswith(("claude-", "anthropic/")):
        return ("claude_api", "Claude API") if uses_claude_credits else ("plan", "Claude Plan")
    return "openrouter_api", "OpenRouter API"


_HARNESS_USAGE_LOCK = threading.Lock()
_harness_usage_inc_cache = {}


def _new_harness_usage_state():
    return {
        "offset": 0,
        "records": {},
        "res_acc": {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0},
        "has_assistant": False,
        "est_thinking": 0,
        "est_out_chars": 0,
        "est_in_chars": 0,
        "ev_tok_per_sec": None,
        "ev_gen_s": 0.0,
        "ev_eval_count": 0,
        "ev_api_s": 0.0,
        "ev_dur_s": 0.0,
        "ev_result_count": 0,
        # Cumulative-result transports (agy_cli): every `result` event restates the whole
        # conversation total for its session_id, so summing them inflates multi-turn threads.
        # Track the per-session max instead, and which session_id each assistant record saw.
        "cumulative_results": False,
        "res_by_sid": {},
        "dur_by_sid": {},
        "records_sid": {},
    }


def _clone_harness_usage_state(st):
    return {
        "offset": st["offset"],
        "records": dict(st["records"]),
        "res_acc": dict(st["res_acc"]),
        "has_assistant": st["has_assistant"],
        "est_thinking": st["est_thinking"],
        "est_out_chars": st["est_out_chars"],
        "est_in_chars": st["est_in_chars"],
        "ev_tok_per_sec": st["ev_tok_per_sec"],
        "ev_gen_s": st["ev_gen_s"],
        "ev_eval_count": st["ev_eval_count"],
        "ev_api_s": st["ev_api_s"],
        "ev_dur_s": st["ev_dur_s"],
        "ev_result_count": st.get("ev_result_count", 0),
        "cumulative_results": bool(st.get("cumulative_results", False)),
        "res_by_sid": {k: dict(v) for k, v in (st.get("res_by_sid") or {}).items()},
        "dur_by_sid": dict(st.get("dur_by_sid") or {}),
        "records_sid": dict(st.get("records_sid") or {}),
    }


def _accumulate_harness_usage_lines(raw, st):
    records = st["records"]
    res_acc = st["res_acc"]
    for obj in _iter_json_lines(raw):
        _pre_recs = len(records)
        _record_message_usage(records, obj)
        if (
            obj.get("type") == "assistant"
            and isinstance(obj.get("message"), dict)
            and isinstance(obj["message"].get("usage"), dict)
        ):
            # Mirror _record_message_usage's id choice so every assistant record can be
            # attributed to the session_id it was seen on (agy compaction resets that id).
            _amsg = obj["message"]
            _amid = _amsg.get("id") or obj.get("uuid") or ("_%d" % _pre_recs)
            st["records_sid"][_amid] = str(obj.get("session_id") or "").strip() or "_default"
            if str(_amsg.get("id") or "").startswith("agy_"):
                st["cumulative_results"] = True
        if obj.get("type") == "system" and obj.get("subtype") == "init":
            # agy emits a bare init event carrying its model; Claude Code CLI (including a
            # CCR-fronted OpenRouter Gemini) always carries tools/claude_code_version, so
            # those transports must never be mistaken for a cumulative agy stream.
            _init_mod = str(obj.get("model") or "").lower()
            if (
                ("gemini" in _init_mod or "antigravity" in _init_mod)
                and "openrouter" not in _init_mod
                and "claude_code_version" not in obj
                and "tools" not in obj
            ):
                st["cumulative_results"] = True
        _ev_dicts = [obj]
        for _key in ("usage", "timings"):
            _sub = obj.get(_key)
            if isinstance(_sub, dict):
                _ev_dicts.append(_sub)
        _msg = obj.get("message")
        if isinstance(_msg, dict) and isinstance(_msg.get("usage"), dict):
            _ev_dicts.append(_msg["usage"])
        for _d in _ev_dicts:
            _rate = None
            for _rk in ("tok_per_sec", "tokens_per_second", "predicted_per_second"):
                _rate = _finite_pos_float(_d.get(_rk))
                if _rate is not None:
                    break
            if _rate is not None and _rate > (st["ev_tok_per_sec"] or 0.0):
                st["ev_tok_per_sec"] = _rate
        if obj.get("type") in ("result", "assistant", "system"):
            # Once per event, in priority order, so nested dicts of the same event do not double-count.
            _gen_s = None
            for _d in _ev_dicts:
                _gen_s = _finite_pos_float(_d.get("eval_duration"))
                if _gen_s is not None:
                    _gen_s = _gen_s / 1e9
                    break
                for _dk in ("gen_duration_s", "generation_s", "eval_duration_s"):
                    _gen_s = _finite_pos_float(_d.get(_dk))
                    if _gen_s is not None:
                        break
                if _gen_s is not None:
                    break
                for _dk in ("gen_duration_ms", "generation_ms", "predicted_ms"):
                    _gen_s = _finite_pos_float(_d.get(_dk))
                    if _gen_s is not None:
                        _gen_s = _gen_s / 1000.0
                        break
                if _gen_s is not None:
                    break
            if _gen_s is not None:
                st["ev_gen_s"] += _gen_s
            for _d in _ev_dicts:
                _cnt = None
                for _ck in ("eval_count", "predicted_n"):
                    _raw_cnt = _d.get(_ck)
                    if _raw_cnt is None or isinstance(_raw_cnt, bool):
                        continue
                    try:
                        _n = int(_raw_cnt)
                    except (TypeError, ValueError):
                        continue
                    if _n > 0:
                        _cnt = _n
                        break
                if _cnt is not None:
                    st["ev_eval_count"] += _cnt
                    break
        if obj.get("type") == "result":
            st["ev_result_count"] = st.get("ev_result_count", 0) + 1
            if obj.get("usage_cumulative") is True:
                st["cumulative_results"] = True
            res_sid = str(obj.get("session_id") or "").strip() or "_default"
            _api_ms = None
            for _d in _ev_dicts:
                _api_ms = _finite_pos_float(_d.get("duration_api_ms"))
                if _api_ms is not None:
                    break
            if _api_ms is not None:
                st["ev_api_s"] += _api_ms / 1000.0
            _dur_ms = None
            for _d in _ev_dicts:
                _dur_ms = _finite_pos_float(_d.get("duration_ms"))
                if _dur_ms is not None:
                    break
            if _dur_ms is not None:
                st["ev_dur_s"] += _dur_ms / 1000.0
                # Cumulative transports restate the whole conversation duration on every
                # result event: keep the per-session max so summing sids stays exact.
                st["dur_by_sid"][res_sid] = max(
                    float(st["dur_by_sid"].get(res_sid) or 0.0), _dur_ms / 1000.0
                )
        if obj.get("type") == "result" and isinstance(obj.get("usage"), dict):
            ru = obj["usage"]
            res_acc["input_tokens"] += int(ru.get("input_tokens") or 0)
            res_acc["cache_creation_input_tokens"] += int(ru.get("cache_creation_input_tokens") or 0)
            res_acc["cache_read_input_tokens"] += int(ru.get("cache_read_input_tokens") or 0)
            res_acc["output_tokens"] += int(ru.get("output_tokens") or 0)
            # res_acc sums every result event (exact for per-turn Claude/Basalt/CCR/Codex
            # streams). Cumulative agy_cli events restate the conversation total, so the
            # per-session max is tracked alongside for _finalize_harness_usage_state.
            _sid_u = st["res_by_sid"].setdefault(
                res_sid,
                {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0},
            )
            for _tk in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
                _sid_u[_tk] = max(int(_sid_u.get(_tk) or 0), int(ru.get(_tk) or 0))
        elif obj.get("type") == "system" and obj.get("subtype") == "thinking_tokens":
            st["has_assistant"] = True
            st["est_thinking"] += max(0, int(obj.get("estimated_tokens_delta") or 0))
        elif obj.get("type") == "harness_user":
            txt = obj.get("text")
            if isinstance(txt, str):
                st["est_in_chars"] += len(txt)
        elif obj.get("type") == "user" and isinstance(obj.get("message"), dict):
            for block in obj["message"].get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    st["est_in_chars"] += len(_result_text(block.get("content")))
        elif obj.get("type") == "assistant" and isinstance(obj.get("message"), dict):
            st["has_assistant"] = True
            for block in obj["message"].get("content") or []:
                if not isinstance(block, dict):
                    continue
                if block.get("text"):
                    st["est_out_chars"] += len(str(block["text"]))
                if block.get("thinking"):
                    st["est_out_chars"] += len(str(block["thinking"]))
                if block.get("type") == "tool_use":
                    st["est_out_chars"] += len(json.dumps(block.get("input") or {}, ensure_ascii=False))


def _finalize_harness_usage_state(st):
    acc, _first_ts = _sum_usage_records(st["records"])
    res_acc = st["res_acc"]
    _tk = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
    if st.get("cumulative_results"):
        # Cumulative transports (agy_cli) restate the whole conversation total on every
        # result event, so res_acc's sum would inflate multi-turn threads 4-7x. Use the
        # per-session max instead, plus assistant records for sessions that have not
        # emitted a result yet (an in-flight turn, or a post-compaction session before
        # its first result) so live turns still show their tokens.
        res_sids = set((st.get("res_by_sid") or {}).keys())
        rec_sids = st.get("records_sid") or {}
        uncovered_records = {
            mid: rec for mid, rec in st["records"].items()
            if rec_sids.get(mid, "_default") not in res_sids
        }
        uncovered_acc, _ = _sum_usage_records(uncovered_records)
        cum_res = {k: sum(int(v.get(k) or 0) for v in (st.get("res_by_sid") or {}).values()) for k in _tk}
        if sum(cum_res.values()) > 0:
            acc = {k: int(cum_res.get(k) or 0) + int(uncovered_acc.get(k) or 0) for k in _tk}
        elif sum(uncovered_acc.values()) > 0:
            acc = uncovered_acc
        else:
            acc = {k: 0 for k in _tk}
        _est_ok = sum(acc.values()) == 0
    else:
        # Per-field max merge: assistant events may report input_tokens with output_tokens == 0
        # (Basalt / CCR streaming pattern), so the `result` usage must never be dropped wholesale.
        if sum(res_acc.values()) > 0:
            acc = {k: max(int(acc.get(k) or 0), int(res_acc.get(k) or 0)) for k in _tk}
        _est_ok = sum(res_acc.values()) == 0 and sum(acc.values()) == 0
    if _est_ok and st["has_assistant"] and (st["est_in_chars"] > 0 or st["est_out_chars"] > 0 or st["est_thinking"] > 0):
        acc = {
            "input_tokens": max(1, st["est_in_chars"] // 4) if st["est_in_chars"] > 0 else 0,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
            "output_tokens": st["est_thinking"] + (max(1, st["est_out_chars"] // 4) if st["est_out_chars"] > 0 else 0),
            "_estimated": True,
        }
    timing = {}
    if st["ev_tok_per_sec"]:
        timing["tok_per_sec"] = st["ev_tok_per_sec"]
    if st["ev_gen_s"] > 0:
        timing["gen_duration_s"] = st["ev_gen_s"]
    if st["ev_eval_count"] > 0:
        timing["eval_count"] = st["ev_eval_count"]
    if st["ev_api_s"] > 0:
        timing["api_duration_s"] = st["ev_api_s"]
    _dur_s = st["ev_dur_s"]
    if st.get("cumulative_results") and st.get("dur_by_sid"):
        # ev_dur_s summed the restated cumulative durations; the per-session max total
        # is the true active time across conversations.
        _sid_dur = sum(float(v or 0.0) for v in st["dur_by_sid"].values())
        if _sid_dur > 0:
            _dur_s = _sid_dur
    if _dur_s > 0:
        timing["duration_s"] = _dur_s
    if st.get("ev_result_count", 0) > 0:
        timing["result_count"] = st["ev_result_count"]
    if timing:
        acc["_timing"] = timing
    return acc


def _copy_usage_result(acc):
    out = dict(acc)
    if isinstance(out.get("_timing"), dict):
        out["_timing"] = dict(out["_timing"])
    return out


def _harness_live_usage(events_path, cumulative_results=None):
    """Aggregate assistant message usage from a harness .events.jsonl (incrementally cached by byte offset).

    ``cumulative_results`` seeds a transport whose `result` events restate the whole
    conversation total (agy_cli) before any line is read; ``None`` keeps the purely
    event-driven detection, so every existing caller is unaffected.
    """
    try:
        stat = events_path.stat()
    except OSError:
        return {}
    seed_cum = bool(cumulative_results)
    key = (stat.st_mtime_ns, stat.st_size, seed_cum)
    path_key = str(events_path)
    with _HARNESS_USAGE_LOCK:
        cached = _harness_usage_cache.get(path_key)
        if cached and cached[0] == key:
            return _copy_usage_result(cached[1])
        inc = _harness_usage_inc_cache.get(path_key) if cached is not None else None
        if (
            inc is not None
            and inc.get("seed_cumulative") == seed_cum
            and stat.st_size >= inc["offset"]
            and stat.st_size > inc["size"]
        ):
            base_state = _clone_harness_usage_state(inc)
            start_offset = inc["offset"]
        else:
            base_state = _new_harness_usage_state()
            start_offset = 0
            if seed_cum:
                base_state["cumulative_results"] = True
    try:
        with events_path.open("rb") as handle:
            if start_offset > 0:
                handle.seek(start_offset)
            chunk = handle.read()
    except OSError:
        return {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}
    last_nl = chunk.rfind(b"\n")
    if last_nl >= 0:
        complete_bytes = chunk[:last_nl + 1]
        trailing_bytes = chunk[last_nl + 1:]
        _accumulate_harness_usage_lines(complete_bytes, base_state)
        base_state["offset"] = start_offset + last_nl + 1
    else:
        trailing_bytes = chunk
    if trailing_bytes.strip():
        temp_state = _clone_harness_usage_state(base_state)
        _accumulate_harness_usage_lines(trailing_bytes, temp_state)
        acc = _finalize_harness_usage_state(temp_state)
    else:
        acc = _finalize_harness_usage_state(base_state)
    base_state["mtime_ns"] = stat.st_mtime_ns
    base_state["size"] = stat.st_size
    base_state["seed_cumulative"] = seed_cum
    with _HARNESS_USAGE_LOCK:
        _harness_usage_inc_cache[path_key] = base_state
        _harness_usage_cache[path_key] = (key, acc)
    return _copy_usage_result(acc)


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_MANAGER_PATTERN_RE = re.compile(
    r"^(?:start\s+)?(?:[^\w\s]+\s*)?([A-Z][a-zA-Z]{1,18})\s*[·•]\s*([^(\n]{2,40})(?:\s*\([^)\n]{0,80}\))?"
)
_NON_AGENT_NAMES = {
    "pr", "review", "task", "step", "run", "session", "thread", "claude",
    "test", "build", "fix", "brief", "note", "update", "start",
    "this", "that", "here", "there", "all", "new",
}
_ALPHA_NAMES = ("wolfe", "neon")
_ALPHA_WORD_RE = re.compile(r"\b(wolfe|neon)\b", re.I)
_ALPHA_NAME_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_ALPHA_TITLE_PREFIX_RE = re.compile(r"^[^A-Za-z0-9]+")
_ALPHA_ROSTER_CACHE = {"sig": None, "names": None}
_ALPHA_ROSTER_LOCK = threading.Lock()


def _alpha_roster_names():
    """Return {lower_name_or_handle: display_name} for every roster Alpha, cached on the roster file's mtime."""
    try:
        st = _council.ALPHAS_PATH.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    with _ALPHA_ROSTER_LOCK:
        cache = _ALPHA_ROSTER_CACHE
        if cache["names"] is not None and cache["sig"] == sig:
            return dict(cache["names"])
        names = {"wolfe": "Wolfe", "neon": "Neon"}
        try:
            roster = _council.list_alphas()
        except (OSError, ValueError):
            roster = []
        for alpha in roster:
            display = " ".join(str(alpha.get("name") or "").split())
            for raw in (alpha.get("handle"), alpha.get("name")):
                key = str(raw or "").strip().lower()
                if _ALPHA_NAME_TOKEN_RE.match(key) and key not in _NON_AGENT_NAMES and display:
                    names.setdefault(key, display)
        cache.update(sig=sig, names=names)
        return dict(names)


_CONT_SUFFIX_RE = re.compile(r"(?:\s*\(cont\.\))+$", re.I)


def _strip_cont_suffix(text):
    """Remove trailing '(cont.)' continuation markers from a thread title or label."""
    return _CONT_SUFFIX_RE.sub("", str(text or "").strip()).strip()


def _roster_alpha_title(text, names):
    """Display name when `text` is an Alpha's name (e.g. '🐺 Kestrel', 'kestrel', or 'Kestrel (cont.)'), else None."""
    cleaned = _strip_cont_suffix(" ".join(str(text or "").split()))
    bare = _ALPHA_TITLE_PREFIX_RE.sub("", cleaned).strip().lower()
    return names.get(bare)
_BOILERPLATE_PREFIX_RE = re.compile(
    r"^(?:"
    r"claude\s*\([^)]{0,80}\)\s*(?:(?:review|build|worker|task)\s+)?brief\.?\s*|"
    r"you(?:'re|\s+are)\s+(?:the\s+|a\s+)?(?:team\s+lead|orchestrator|manager|reviewer|read-only\s+(?:code\s+)?reviewer|builder|agent|worker|pup|verifier|researcher)(?:\s+for\s+[^.\n:]{1,80})?[^.\n:]*[.\n:]*\s*|"
    r"your\s+task(?:\s+is)?\s*[:\-]?\s*|"
    r"review\s+brief\.?\s*|"
    r"working\s+for\s+(?:wolfe|neon)[^.\n:]*[.\n:]\s*|"
    r"read-only\s+code\s+review\s+of\s+|"
    r"below\s+is\s+a\s+|"
    r"take\s+a\s+look\s+at\s+(?:our\s+|the\s+)?|"
    r"please\s+|can\s+you\s+"
    r")+",
    re.I,
)
_STOPWORDS = {
    "the", "a", "an", "of", "on", "in", "for", "to", "and", "or", "is", "are", "was", "were",
    "be", "been", "with", "from", "by", "at", "as", "that", "this", "these", "those", "it",
    "its", "our", "your", "my", "we", "you", "they", "them", "their", "one", "two", "three",
    "small", "team", "repo", "repository", "project", "code", "coding", "agents", "agent",
    "tell", "me", "why", "might", "have", "either", "about", "into", "first", "read", "claude",
    "claudemd", "docs", "changes", "change", "file", "files", "commit", "branch", "pull",
    "request", "working", "work", "wolfepack", "wolfe", "neon", "alpha", "beta", "pup",
    "task", "brief", "builder", "verifying", "verify", "when", "seems", "like", "feel",
    "free", "below", "also", "just", "here", "what", "how", "there", "some", "any",
}


def _short_branch_label(branch):
    b = str(branch or "").strip()
    if not b:
        return ""
    for prefix in ("wolfe/", "neon/", "feat/", "fix/", "dh/"):
        if b.lower().startswith(prefix) and len(b) > len(prefix):
            b = b[len(prefix):]
            break
    if "/" in b and len(b) > 22:
        b = b.rsplit("/", 1)[-1]
    return b if len(b) <= 22 else b[:20].rstrip("-/") + ".."


def _parse_named_agent(text):
    """Parse 'Name · Team Name (...)' into (name, team), else (None, None)."""
    s = " ".join(str(text or "").splitlines()[0].split()).strip() if text else ""
    if not s or _UUID_RE.match(s):
        return None, None
    m = _MANAGER_PATTERN_RE.match(s)
    if not m:
        return None, None
    name = m.group(1).strip()
    team = " ".join(m.group(2).split()).strip(" -–—:·•")
    if not name or not team or name.lower() in _NON_AGENT_NAMES:
        return None, None
    return name, team


_GUARDRAIL_PREFIX_RE = re.compile(
    r"^(?:\s*\[[^\]\n]{0,600}(?:GUARDRAIL|INCIDENT-WATCH\s+ONLY)[^\]\n]{0,600}\]\s*)+",
    re.I,
)
_GUARDRAIL_TRUNCATED_PREFIX_RE = re.compile(
    r"^\s*\[(?:HEADLESS\s+PUP\s+GUARDRAIL|LOW-SPEND\s+(?:BUILDER|REVIEWER)\s+GUARDRAIL|INCIDENT-WATCH\s+ONLY)\b[^\]\n]*$",
    re.I,
)


def _strip_guardrail_prefixes(text):
    cleaned = _GUARDRAIL_PREFIX_RE.sub("", str(text or "")).strip()
    if cleaned and _GUARDRAIL_TRUNCATED_PREFIX_RE.match(cleaned):
        cleaned = ""
    return cleaned


def _guardrail_role_hint(text):
    s = str(text or "").lstrip()
    if not s.startswith("["):
        return None
    low = s[:120].lower()
    if low.startswith("[low-spend reviewer guardrail"):
        return "reviewer"
    if low.startswith(("[headless pup guardrail", "[low-spend builder guardrail")):
        return "pup"
    return None


def _clean_custom_title(title):
    text = " ".join(_strip_guardrail_prefixes(title).split()).strip()
    if not text or _UUID_RE.match(text):
        return ""
    name, team = _parse_named_agent(text)
    if name and team:
        formatted = "%s · %s" % (name, team)
        return formatted if len(formatted) <= 38 else formatted[:35].rstrip() + "..."
    if text.lower().startswith("start ") and len(text) > 12:
        rest = text[6:].strip()
        if rest.lower().startswith("the "):
            rest = rest[4:].strip()
        text = rest
    if ":" in text and len(text) > 32:
        head, tail = text.split(":", 1)
        if len(head.strip()) >= 8 and len(head.strip()) <= 30:
            text = head.strip()
        elif len(tail.strip()) >= 6:
            text = tail.strip()
    if "(" in text and len(text) > 28:
        before = text.split("(", 1)[0].strip()
        if len(before) >= 8:
            text = before
    return text if len(text) <= 36 else text[:33].rstrip() + "..."


_ROLE_ALIASES = {
    "alpha": "alpha",
    "wolfe": "alpha",
    "orchestrator": "alpha",
    "den_lead": "alpha",
    "beta": "beta",
    "manager": "beta",
    "pup": "pup",
    "worker": "pup",
    "reviewer": "reviewer",
}


def _normalize_role(role):
    if not isinstance(role, str):
        return None
    return _ROLE_ALIASES.get(role.strip().lower())


def _is_delegated_brief(label):
    low = " ".join(str(label or "").split()).strip().lower()
    if not low:
        return False
    return bool(
        re.match(r"^(?:you(?:'re|\s+are)\s+(?:a\s+|the\s+)?(?:builder|worker|pup|verifier)|claude\s*\([^)]+\)\s*(?:review|build|worker|task)?\s*brief)", low)
    )


def _detect_role(source, label, custom_title="", explicit_role=None, is_subagent=False, git_branch=None):
    norm = _normalize_role(explicit_role)
    if norm:
        return norm
    combined = ("%s %s" % (custom_title or "", label or "")).lower()
    if "reviewer" in combined or "code review" in combined or "read-only code review" in combined or "review brief" in combined or re.search(r"\breview\s+pr\s*#?\d+", combined):
        return "reviewer"
    if is_subagent or _is_delegated_brief(label):
        return "pup"

    alpha_roster = _alpha_roster_names()
    name_ct, team_ct = _parse_named_agent(custom_title or "")
    name_lb, team_lb = _parse_named_agent(label or "")
    matched_name = name_ct or name_lb
    matched_team = team_ct or team_lb
    if matched_name and matched_team:
        if matched_name.lower() in _ALPHA_NAMES or matched_name.lower() in alpha_roster:
            return "alpha"
        return "beta"
    if _roster_alpha_title(custom_title, alpha_roster) or _roster_alpha_title(label, alpha_roster):
        return "alpha"

    if source == "claude":
        br_low = str(git_branch or "").strip().lower()
        if (
            _ALPHA_WORD_RE.search(custom_title or "")
            or "alpha" in combined
            or "team lead" in combined
            or "you're the orchestrator" in combined
            or "you are the orchestrator" in combined
            or br_low.startswith(("wolfe/", "neon/"))
        ):
            return "alpha"
        if "beta" in combined or "manager" in combined or "design team" in combined or "architect" in combined or "planner" in combined:
            return "beta"
    return "pup"


def _alpha_identity(custom_title, raw_label, git_branch=""):
    # Roster Alphas match only as 'Name · Team' or an exact name; free-text word matching stays wolfe/neon only.
    alpha_names = _alpha_roster_names()
    name, team = _parse_named_agent(custom_title or "")
    if not (name and name.lower() in alpha_names):
        n2, t2 = _parse_named_agent(raw_label or "")
        if n2 and n2.lower() in alpha_names:
            name, team = n2, t2
    if name and name.lower() in alpha_names:
        base = alpha_names[name.lower()]
        sub = team if team and team.lower() not in ("alpha", "team lead", "orchestrator") else ""
        return base, sub

    exact = _roster_alpha_title(custom_title, alpha_names)
    if exact:
        return exact, ""
    m = _ALPHA_WORD_RE.search(custom_title or "")
    if m:
        return m.group(1).capitalize(), ""
    br_low = str(git_branch or "").strip().lower()
    if br_low.startswith("neon/"):
        return "Neon", ""
    if br_low.startswith("wolfe/"):
        return "Wolfe", ""
    exact = _roster_alpha_title(raw_label, alpha_names)
    if exact:
        return exact, ""
    m_lbl = _ALPHA_WORD_RE.search(raw_label or "")
    if m_lbl:
        return m_lbl.group(1).capitalize(), ""
    return "Wolfe", ""


def _smart_title(custom_title, raw_label, role, fallback_id="", git_branch=""):
    if role == "alpha":
        base, sub = _alpha_identity(custom_title, raw_label, git_branch)
        return "%s · %s" % (base, sub) if sub else base

    if role == "beta":
        name, team = _parse_named_agent(custom_title or "")
        if not (name and team):
            name, team = _parse_named_agent(raw_label or "")
        if name and team:
            formatted = "%s · %s" % (name, team)
            return formatted if len(formatted) <= 38 else formatted[:35].rstrip() + "..."

    ct = _clean_custom_title(custom_title)
    if ct:
        if ct.lower() == "review" and git_branch:
            return "Review · %s" % _short_branch_label(git_branch)
        return ct[0].upper() + ct[1:] if len(ct) > 1 else ct.upper()

    raw = " ".join(_strip_guardrail_prefixes(raw_label).split()).strip()
    if raw and not _UUID_RE.match(raw):
        low = raw.lower()
        is_brief = (
            low.startswith("you are ")
            or low.startswith("you're ")
            or low.startswith("read-only ")
            or low.startswith("we're running ")
            or _is_delegated_brief(raw)
            or len(raw) > 42
        )
        if not is_brief:
            return raw

        pr_match = re.search(r"\bPR\s*#?(\d+)\b", raw, re.I)
        if pr_match:
            suffix = "Review" if role == "reviewer" else "Task"
            return "PR %s %s" % (pr_match.group(1), suffix)

        name_match = re.match(r"^([A-Z][a-z]{2,14})\s+(?:is|runs|leads|handles)\b", raw)
        if name_match and name_match.group(1).lower() not in _NON_AGENT_NAMES:
            agent_name = name_match.group(1)
            rest_words = re.findall(r"[A-Za-z0-9][A-Za-z0-9._-]*", raw[name_match.end():])
            picked = [w for w in rest_words if w.lower() not in _STOPWORDS][:2]
            if picked:
                return "%s · %s" % (agent_name, " ".join(w.capitalize() for w in picked))
            return agent_name

        stripped = _BOILERPLATE_PREFIX_RE.sub("", raw)
        stripped = re.sub(r"\([^)]{0,120}\)", " ", stripped)
        tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]*", stripped or raw)
        picked = []
        for tok in tokens:
            low_t = tok.lower()
            if low_t in _STOPWORDS or len(low_t) <= 1 or _UUID_RE.match(tok):
                continue
            if low_t not in [p.lower() for p in picked]:
                picked.append(tok)
            if len(picked) == 3:
                break
        if picked:
            if len(picked) == 1 and picked[0].isdigit():
                suffix = "Review" if role == "reviewer" else "Task"
                return "PR %s %s" % (picked[0], suffix)
            phrase = " ".join(w if w.isupper() else w.capitalize() for w in picked)
            if phrase.lower() == "review" and git_branch:
                return "Review · %s" % _short_branch_label(git_branch)
            return phrase
        if role == "reviewer":
            return ("Review · %s" % _short_branch_label(git_branch)) if git_branch else "PR Code Reviewer"
        return "Pup Session"

    return str(fallback_id or "Pup Session")[:24]


def _repo_root(cwd):
    if not cwd:
        return ""
    norm = str(cwd).replace("\\", "/").rstrip("/")
    idx = norm.lower().find("/.claude/worktrees/")
    if idx != -1:
        norm = norm[:idx]
    return norm.lower()


# --- session listing -----------------------------------------------------------------


_USAGE_TOKEN_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def _usage_has_tokens(usage):
    """True when a usage dict carries at least one non-zero token count."""
    if not isinstance(usage, dict):
        return False
    return any(int(usage.get(k) or 0) > 0 for k in _USAGE_TOKEN_KEYS)


# --- ghost-running reconciliation -------------------------------------------------------
# A run whose meta still says "running" after the turn actually finished is a ghost: the
# sidebar shows it busy, the Workload Guard counts it, and reply endpoints 409 on it.
# The reconciler infers the true status from the evidence on disk (exit_code, terminal
# usage, the last result event, process liveness) before anything trusts the stored label.
_TERMINAL_USAGE_SUBTYPES = frozenset({
    "success", "error", "error_max_turns", "error_during_execution",
    "failed", "cancelled", "canceled",
})
_HARNESS_RESULT_ERROR_SUBTYPES = frozenset({"error", "error_during_execution", "failed"})


def _harness_usage_wrap(meta_dict):
    meta = meta_dict if isinstance(meta_dict, dict) else {}
    wrap = meta.get("usage")
    return wrap if isinstance(wrap, dict) else {}


def _harness_usage_subtype(meta_dict):
    """Lowercased usage subtype from the meta usage wrapper (or its inner usage dict)."""
    usage = _harness_usage_wrap(meta_dict)
    inner = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}
    for src in (usage, inner):
        st = str(src.get("subtype") or "").strip().lower()
        if st:
            return st
    return ""


def _harness_usage_is_error(meta_dict):
    """True/False from the usage wrapper's is_error flag, or None when absent."""
    usage = _harness_usage_wrap(meta_dict)
    inner = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}
    for src in (usage, inner):
        if "is_error" in src:
            return bool(src.get("is_error"))
    return None


def _harness_has_exit_code(meta_dict):
    ec = (meta_dict if isinstance(meta_dict, dict) else {}).get("exit_code")
    return isinstance(ec, int) and not isinstance(ec, bool)


def _harness_raw_exit_code(meta_dict):
    ec = (meta_dict if isinstance(meta_dict, dict) else {}).get("exit_code")
    if isinstance(ec, int) and not isinstance(ec, bool):
        return ec
    return None


def _harness_has_terminal_usage(meta_dict):
    return (
        _harness_usage_subtype(meta_dict) in _TERMINAL_USAGE_SUBTYPES
        or _harness_usage_is_error(meta_dict) is not None
    )


def _harness_has_finished_at(meta_dict):
    meta = meta_dict if isinstance(meta_dict, dict) else {}
    return bool(str(meta.get("finished_at") or "").strip())


def _infer_terminal_status(meta_dict, last_result_ev):
    """Map terminal evidence (usage wrapper, exit_code, last result event) to a final status."""
    meta = meta_dict if isinstance(meta_dict, dict) else {}
    usage_wrap = _harness_usage_wrap(meta)
    usage_inner = usage_wrap.get("usage") if isinstance(usage_wrap.get("usage"), dict) else {}
    hit_max_turns = bool(
        meta.get("hit_max_turns")
        or usage_wrap.get("hit_max_turns")
        or usage_inner.get("hit_max_turns")
    )
    usage_subtype = _harness_usage_subtype(meta)
    ev_subtype = str((last_result_ev or {}).get("subtype") or "").strip().lower()
    if hit_max_turns or usage_subtype == "error_max_turns" or ev_subtype == "error_max_turns":
        return "partial" if hit_max_turns else "error"
    has_exit = _harness_has_exit_code(meta)
    raw_exit = _harness_raw_exit_code(meta)
    if last_result_ev is not None:
        if last_result_ev.get("is_error") or ev_subtype in _HARNESS_RESULT_ERROR_SUBTYPES:
            return "error"
        if has_exit and raw_exit != 0:
            return "error"
        return "done"
    if has_exit or _harness_has_terminal_usage(meta):
        usage_is_error = _harness_usage_is_error(meta)
        if usage_is_error is True or usage_subtype in _HARNESS_RESULT_ERROR_SUBTYPES:
            return "error"
        if has_exit and raw_exit != 0:
            return "error"
        if usage_subtype in ("cancelled", "canceled"):
            return "stopped"
        return "done"
    return "stopped"


def _reconcile_harness_status(meta_dict, events_path=None, *, canonical_id=None, warm_info=None, now_ts=None):
    """True status for a run whose meta may lag reality (the ghost-running fix).

    Returns ``"running"`` only when live evidence supports it; otherwise the inferred
    terminal status. ``warm_info`` is the warm-pool entry for the run (or None);
    ``canonical_id`` (``harness:<run_id>``) gates the in-flight provider check.
    """
    meta = meta_dict if isinstance(meta_dict, dict) else {}
    raw_status = str(meta.get("status") or "").strip().lower()
    if warm_info and warm_info.get("busy"):
        return "running"
    if raw_status != "running":
        return meta.get("status") or ("done" if warm_info else meta.get("status"))
    if canonical_id:
        with _PARENT_WAKE_LOCK:
            if canonical_id in _ACTIVE_PROVIDER_RUNS:
                return "running"
    last_result_ev, has_open_turn, ev_mtime = _harness_last_turn_result(events_path)
    has_exit = _harness_has_exit_code(meta)
    has_term_usage = _harness_has_terminal_usage(meta)
    if warm_info and not warm_info.get("busy"):
        # Warm worker idle: the turn it ran is finished whatever the label says.
        if last_result_ev is not None or has_exit or has_term_usage:
            return _infer_terminal_status(meta, last_result_ev)
        return "done"
    if not _pid_alive(meta.get("pid")):
        return _infer_terminal_status(meta, last_result_ev)
    ref_now = time.time() if now_ts is None else float(now_ts)
    if _harness_has_finished_at(meta):
        return _infer_terminal_status(meta, last_result_ev)
    if last_result_ev is not None:
        # On a cold re-dispatch (_launch_worker), meta is stamped running before the
        # worker appends its new harness_user line; ignore a prior turn's result event
        # whose file mtime is no newer than this turn's dispatch stamp while no
        # exit_code has been recorded yet.
        dispatch_dt = _parse_ts(meta.get("turn_started_at") or meta.get("updated_at") or meta.get("started_at"))
        stale_prior_result = (
            not has_exit
            and dispatch_dt is not None
            and ev_mtime is not None
            and float(ev_mtime) <= dispatch_dt.timestamp()
        )
        if not stale_prior_result and (
            has_exit or has_term_usage
            or (ev_mtime is not None and (ref_now - float(ev_mtime)) >= 5.0)
        ):
            return _infer_terminal_status(meta, last_result_ev)
    if has_exit and has_term_usage and not has_open_turn:
        return _infer_terminal_status(meta, last_result_ev)
    return "running"


def _enrich_harness_entry(meta, key, events_path=None):
    meta_dict = dict(meta)
    run_id = meta_dict.get("run_id") or key
    canonical_id = "harness:%s" % run_id
    warm_info = _WARM_POOL.info(canonical_id)
    if events_path is None:
        _, events_path = _find_harness_files(run_id)
    status = _reconcile_harness_status(meta_dict, events_path, canonical_id=canonical_id, warm_info=warm_info)
    session_id = meta_dict.get("session_id") or None
    cwd = meta_dict.get("cwd") or None
    model = meta_dict.get("model")
    resolved_model = meta_dict.get("resolved_model")
    label = _coerce_text(meta_dict.get("label")) or run_id
    usage_wrap = meta_dict.get("usage") if isinstance(meta_dict.get("usage"), dict) else {}
    last_u = usage_wrap.get("usage") if isinstance(usage_wrap.get("usage"), dict) else None
    cost_override = usage_wrap.get("total_cost_usd")
    live_u = _harness_live_usage(
        events_path,
        cumulative_results=(str(meta_dict.get("transport") or "").strip().lower() == "agy_cli"),
    )
    # Priority: exact live usage, then the exact `result`-event usage, then the estimated
    # fallback for stopped runs, then whatever is available.
    if _usage_has_tokens(live_u) and not (isinstance(live_u, dict) and live_u.get("_estimated")):
        raw_u = live_u
        is_sampled = False
    elif _usage_has_tokens(last_u):
        raw_u = last_u
        is_sampled = bool(usage_wrap.get("estimated"))
    elif _usage_has_tokens(live_u):
        raw_u = live_u
        is_sampled = True
    else:
        raw_u = last_u if last_u is not None else live_u
        is_sampled = False
    actual_model = str(meta_dict.get("actual_model") or "").strip() or _harness_actual_model(events_path)
    blocker_summary = _sanitize_preview_text(meta_dict.get("blocker_summary") or "")
    requested_target = resolved_model or model
    model_mismatch = bool(actual_model and not _models_match(requested_target, actual_model, requested_alias=model or ""))
    mismatch_detail = ""
    if model_mismatch:
        mismatch_detail = f"Requested {requested_target}, actual model ran: {actual_model}"
    pricing_model = actual_model if model_mismatch else model
    pricing_resolved = actual_model if model_mismatch else resolved_model
    stats = _compute_usage_stats(pricing_model, pricing_resolved, raw_u, total_cost_override=cost_override, sampled=is_sampled)
    compaction_count = int(meta_dict.get("compaction_count") or 0)
    has_pending_compaction = bool(str(meta_dict.get("pending_compaction_summary") or "").strip())
    if has_pending_compaction:
        ctx_used = 0
    else:
        ctx_used = _harness_context_tokens(events_path)
        if ctx_used is None and compaction_count == 0 and isinstance(raw_u, dict):
            ctx_used = (
                int(raw_u.get("input_tokens") or 0)
                + int(raw_u.get("cache_creation_input_tokens") or 0)
                + int(raw_u.get("cache_read_input_tokens") or 0)
                + int(raw_u.get("output_tokens") or 0)
            )
        if ctx_used is None:
            ctx_used = 0
    _attach_context_stats(stats, pricing_model, pricing_resolved, ctx_used)
    event_timing = live_u.get("_timing") if isinstance(live_u, dict) else None
    if isinstance(event_timing, dict):
        event_timing = dict(event_timing)  # never mutate the cached _timing dict in place
    turn_started_at = meta_dict.get("turn_started_at")
    completed_dur_s = _finite_pos_float(event_timing.get("duration_s")) if isinstance(event_timing, dict) else None
    live_dur_s = None
    if status == "running":
        active_start_iso = turn_started_at
        if not active_start_iso and str(meta_dict.get("transport") or "") == "agy_cli":
            active_start_iso = meta_dict.get("updated_at") or meta_dict.get("started_at")
        if active_start_iso:
            start_dt = _parse_ts(active_start_iso)
            if start_dt is not None:
                in_flight_s = max(0.0, (_utcnow() - start_dt).total_seconds())
                live_dur_s = (completed_dur_s or 0.0) + in_flight_s
                eff_timing = dict(event_timing) if isinstance(event_timing, dict) else {}
                eff_timing["active_turn"] = True
                if live_dur_s >= 0.1:
                    eff_timing["duration_s"] = live_dur_s
                event_timing = eff_timing
    _attach_tok_rate_stats(stats, meta_dict=meta_dict, event_timing=event_timing)
    _, git_branch = _git_branch_for(cwd)
    role = _detect_role("harness", label, explicit_role=meta_dict.get("role"), git_branch=git_branch)
    display_title = _smart_title("", label, role, fallback_id=run_id, git_branch=git_branch)
    parent_id = _safe_optional_parent_ref(meta_dict.get("parent_id"), self_id=canonical_id)
    parent_session_id = _safe_optional_parent_ref(meta_dict.get("parent_session_id"), self_id=canonical_id)
    raw_pack_id = meta_dict.get("pack_id")
    pack_id = raw_pack_id.strip() if isinstance(raw_pack_id, str) and raw_pack_id.strip() else None
    out = {
        "id": canonical_id,
        "source": "harness",
        "run_id": run_id,
        "session_id": session_id,
        "agy_conversation_id": meta_dict.get("agy_conversation_id") or None,
        "prior_session_ids": [str(x) for x in (meta_dict.get("prior_session_ids") or []) if x],
        "parent_session_id": parent_session_id,
        "parent_id": parent_id,
        "parent_detached": bool(meta_dict.get("parent_detached")),
        "pack_id": pack_id,
        "sender": meta_dict.get("sender") or "orchestrator",
        "role": role,
        "label": label,
        "display_title": display_title,
        "model": model,
        "resolved_model": resolved_model,
        "actual_model": actual_model,
        "model_mismatch": model_mismatch,
        "mismatch_detail": mismatch_detail,
        "fallback_notice": str(meta_dict.get("fallback_notice") or ""),
        "fallback_level": int(meta_dict.get("fallback_level") or 0),
        "transport": str(meta_dict.get("transport") or ""),
        "cwd": cwd,
        "permission_mode": meta_dict.get("permission_mode"),
        "effort": meta_dict.get("effort") or None,
        "status": status,
        "hit_max_turns": bool(meta_dict.get("hit_max_turns") or usage_wrap.get("hit_max_turns") or (status == "partial")),
        "is_warm": bool(warm_info),
        "warm_turns": int(warm_info.get("turns") or 0) if warm_info else 0,
        "started_at": meta_dict.get("started_at"),
        "updated_at": meta_dict.get("updated_at") or meta_dict.get("started_at"),
        "finished_at": meta_dict.get("finished_at"),
        "duration_s": (round(live_dur_s, 1) if live_dur_s is not None and live_dur_s >= 0.1 else meta_dict.get("duration_s")),
        "turn_started_at": turn_started_at if status == "running" else None,
        "completed_duration_s": round(completed_dur_s, 3) if completed_dur_s else None,
        "exit_code": meta_dict.get("exit_code"),
        "usage": meta_dict.get("usage"),
        "stats": stats,
        "uses_claude_model": bool("claude" in str((actual_model or model or "")).lower()),
        "is_subagent": False,
        "compaction_count": int(meta_dict.get("compaction_count") or 0),
        "last_compacted_at": meta_dict.get("last_compacted_at") or None,
        "has_pending_compaction": has_pending_compaction,
        "shift_number": int(meta_dict.get("shift_number") or 1),
        "rotated_from": meta_dict.get("rotated_from") or None,
        "rotated_to": meta_dict.get("rotated_to") or None,
        "rotated_at": meta_dict.get("rotated_at") or None,
        "rotation_reason": meta_dict.get("rotation_reason") or None,
        "alpha_id": meta_dict.get("alpha_id") or None,
        "project_id": meta_dict.get("project_id") or None,
        "last_assistant_snippet": _harness_last_assistant_snippet(events_path),
        "blocker_summary": blocker_summary,
        "can_reply": bool(cwd and (session_id or status != "running")),
        "can_stop": bool(status == "running"),
    }
    b_src, b_lbl = _session_billing_info(out, meta_dict=meta_dict)
    out["billing_source"] = b_src
    out["billing_label"] = b_lbl
    return out


_HARNESS_ENTRY_CACHE_LOCK = threading.Lock()
_HARNESS_ENTRY_CACHE = {}  # meta_path_str -> (sig_tuple, git_branch, cached_entry_dict)
_HARNESS_ENTRY_CACHE_MAX = 2048


def _clone_harness_entry(entry):
    out = dict(entry)
    if isinstance(entry.get("stats"), dict):
        out["stats"] = dict(entry["stats"])
    if isinstance(entry.get("prior_session_ids"), list):
        out["prior_session_ids"] = list(entry["prior_session_ids"])
    if isinstance(entry.get("usage"), dict):
        out["usage"] = copy.deepcopy(entry["usage"])
    return out


def _list_harness_sessions():
    sessions = []
    seen = set()
    has_api_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    for rdir in _all_runs_dirs():
        meta_entries = []
        ev_map = {}
        try:
            with os.scandir(rdir) as it:
                for dir_entry in it:
                    name = dir_entry.name
                    if name.endswith(".meta.json"):
                        try:
                            st = dir_entry.stat()
                        except OSError:
                            continue
                        meta_entries.append((dir_entry.path, name, st.st_mtime_ns, st.st_size))
                    elif name.endswith(".events.jsonl"):
                        try:
                            st = dir_entry.stat()
                        except OSError:
                            continue
                        stem = name[: -len(".events.jsonl")]
                        ev_map[stem] = (dir_entry.path, st.st_mtime_ns, st.st_size)
        except OSError:
            continue
        for path_key, name, meta_mtime_ns, meta_size in meta_entries:
            meta_sig = (meta_mtime_ns, meta_size)
            stem_run_id = name[: -len(".meta.json")]
            ev_info = ev_map.get(stem_run_id)
            if ev_info is not None:
                ev_path_str, ev_mtime_ns, ev_size = ev_info
                ev_sig = (ev_mtime_ns, ev_size)
            else:
                ev_path_str = None
                ev_sig = (0, 0)
            sig = (meta_sig, ev_sig, has_api_key)
            with _HARNESS_ENTRY_CACHE_LOCK:
                cached = _HARNESS_ENTRY_CACHE.get(path_key)
            if cached is not None and cached[0] == sig:
                _cached_sig, cached_branch, cached_entry = cached
                cached_run_id = cached_entry["run_id"]
                if (
                    cached_run_id not in seen
                    and _WARM_POOL.info(cached_entry["id"]) is None
                    and _git_branch_for(cached_entry.get("cwd"))[1] == cached_branch
                ):
                    seen.add(cached_run_id)
                    sessions.append(_clone_harness_entry(cached_entry))
                    continue
                if cached_run_id in seen:
                    continue
            try:
                meta = json.loads(pathlib.Path(path_key).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            run_id = meta.get("run_id") or stem_run_id
            if run_id in seen:
                continue
            seen.add(run_id)
            ev_for_run = pathlib.Path(ev_path_str) if (run_id == stem_run_id and ev_path_str is not None) else None
            entry = _enrich_harness_entry(meta, run_id, events_path=ev_for_run)
            if (
                run_id == stem_run_id
                and str(meta.get("status") or "").strip().lower() != "running"
                and entry.get("status") != "running"
                and not entry.get("is_warm")
            ):
                branch_val = _git_branch_for(entry.get("cwd"))[1]
                with _HARNESS_ENTRY_CACHE_LOCK:
                    if len(_HARNESS_ENTRY_CACHE) >= _HARNESS_ENTRY_CACHE_MAX:
                        _HARNESS_ENTRY_CACHE.pop(next(iter(_HARNESS_ENTRY_CACHE)))
                    _HARNESS_ENTRY_CACHE[path_key] = (sig, branch_val, _clone_harness_entry(entry))
            sessions.append(entry)
    return sessions


# Transcripts can be gigabytes, so listings only read bounded head/tail windows.
HEAD_BYTES = 262144
TAIL_BYTES = 262144
LABEL_SEARCH_BYTES = 4194304
LIST_CACHE_SECONDS = 10.0

_scan_cache = {}
_walk_cache = {"at": 0.0, "files": []}
_roots_cache = {"at": 0.0, "roots": []}


def _tail_bytes(path, limit):
    """Return up to `limit` bytes from the end of the file."""
    size = path.stat().st_size
    with path.open("rb") as handle:
        if size > limit:
            handle.seek(size - limit)
            return handle.read(limit)
        return handle.read()


def _iter_json_lines(raw):
    """Yield parsed JSON objects from raw bytes; skip partial/broken lines."""
    for line in raw.split(b"\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            continue
        if isinstance(obj, dict):
            yield obj


def _claude_line_ts(obj):
    ts = _parse_ts(obj.get("timestamp"))
    if ts is not None:
        return _iso(ts)
    return None


def _user_text_of(message):
    """Extract human-typed text from a user message's content (string or blocks)."""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                value = block.get("text")
                if isinstance(value, str):
                    parts.append(value)
        return "\n".join(parts)
    return ""


def _first_user_prompt(obj):
    """Return the label text for a user line, or None if it is not a real prompt."""
    if obj.get("type") != "user" or obj.get("isMeta") or obj.get("isCompactSummary"):
        return None
    message = obj.get("message")
    if not isinstance(message, dict):
        return None
    text = _user_text_of(message).strip()
    if not text or text.startswith("<"):
        return None
    text = _strip_guardrail_prefixes(text)
    if not text:
        return None
    one_line = " ".join(text.split())
    if len(one_line) > 100:
        one_line = one_line[:100]
    return one_line


def _router_profiles_dirs():
    """Candidate claude-code-router `profiles` directories across platforms."""
    dirs = []
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        dirs.append(pathlib.Path(appdata) / "claude-code-router" / "profiles")
    home = pathlib.Path.home()
    dirs.extend([
        home / "Library" / "Application Support" / "claude-code-router" / "profiles",
        home / ".config" / "claude-code-router" / "profiles",
        home / ".claude-code-router" / "profiles",
    ])
    return dirs


def _claude_projects_roots():
    """Every directory that can hold Claude Code transcripts, default install first.

    A plain install writes transcripts under `~/.claude/projects`. When Claude Code
    is driven through a router (claude-code-router), the active profile redirects the
    config dir, so that profile's transcripts live under the router's `profiles` tree
    instead. Scanning every root keeps sessions visible however they were launched.
    `WOLFEDEN_PROJECTS_DIRS` (os.pathsep-separated) adds extra roots (the default
    root is always scanned first and cannot be removed this way).
    """
    cached = _roots_cache.get("roots")
    if cached and time.monotonic() - _roots_cache["at"] < LIST_CACHE_SECONDS:
        return list(cached)
    roots = []
    seen = set()

    def _add(raw):
        if not raw:
            return
        try:
            candidate = pathlib.Path(str(raw)).expanduser()
            resolved = candidate.resolve()
        except (OSError, ValueError):
            return
        key = str(resolved).casefold()
        # Skip exact duplicates and any root nested inside one already added
        # (walking both would list the same file twice under two ids).
        for existing in seen:
            if key == existing or key.startswith(existing.rstrip("/") + "/") or existing.startswith(key.rstrip("/") + "/"):
                return
        seen.add(key)
        roots.append(candidate)

    _add(PROJECTS_DIR)
    for chunk in os.environ.get("WOLFEDEN_PROJECTS_DIRS", "").split(os.pathsep):
        if chunk.strip():
            _add(chunk.strip())
    for router_root in _router_profiles_dirs():
        try:
            for profile_projects in sorted(router_root.glob("*/projects")):
                if profile_projects.is_dir():
                    _add(profile_projects)
            for profile_projects in sorted(router_root.glob("*/*/projects")):
                if profile_projects.is_dir():
                    _add(profile_projects)
        except OSError:
            continue
    # Single atomic swap so a concurrent reader never sees roots without a
    # matching timestamp (or vice versa).
    _roots_cache["roots"] = roots
    _roots_cache["at"] = time.monotonic()
    return list(roots)


def _has_claude_projects_root():
    """True if at least one known transcript root exists on disk."""
    return any(root.is_dir() for root in _claude_projects_roots())


_ROOT_TAG_DIR = "_root"


def _root_tag(root):
    """Short, stable, order-independent tag for a projects root (hash of its path)."""
    try:
        key = str(root.resolve()).casefold()
    except OSError:
        key = str(root).casefold()
    return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:8]


def _split_root_tag(rel):
    """Split an id segment into (tag, bare_rel).

    Ids for the default root are the bare relative path (byte-stable with ids
    written before multi-root scanning). Ids for any other root are
    `_root/<tag>/<bare_rel>`. A segment that merely *looks* tagged but whose tag
    matches no current root is returned as (None, original), so a genuine file
    named like a tag is not misread.
    """
    if not rel.startswith(_ROOT_TAG_DIR + "/"):
        return None, rel
    parts = rel.split("/", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return None, rel
    tag, bare = parts[1], parts[2]
    if any(_root_tag(root) == tag for index, root in enumerate(_claude_projects_roots()) if index > 0):
        return tag, bare
    return None, rel


def _transcript_rel(path):
    """Return (rel, tag) locating `path` under a known projects root.

    `rel` is the path relative to the root that holds it; `tag` is None for the
    default root (so its ids stay byte-stable) and a stable hash for any other
    root, so equal relative paths under two roots never collapse onto one id.
    Raises LookupError if the path is under no known root (a walk/encode race):
    better to skip a session than to alias two of them onto one id.
    """
    for index, root in enumerate(_claude_projects_roots()):
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            continue
        return rel, (None if index == 0 else _root_tag(root))
    raise LookupError("transcript is under no known projects root: %s" % path)


def encode_transcript_id(rel, tag):
    """Encode a transcript's relative path (+ root tag) into a session id."""
    payload = rel if not tag else "%s/%s/%s" % (_ROOT_TAG_DIR, tag, rel)
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def _walk_transcripts():
    """List (mtime, path, size) for every transcript under the known roots, cached briefly."""
    now = time.monotonic()
    if _walk_cache["files"] and now - _walk_cache["at"] < LIST_CACHE_SECONDS:
        return _walk_cache["files"]
    found = []
    for root in _claude_projects_roots():
        stack = [str(root)]
        while stack:
            folder = stack.pop()
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                            elif entry.name.endswith(".jsonl"):
                                info = entry.stat(follow_symlinks=False)
                                found.append((info.st_mtime, entry.path, info.st_size))
                        except OSError:
                            continue
            except OSError:
                continue
    _walk_cache["files"] = found
    _walk_cache["at"] = now
    return found


def _resolve_claude_status(entry_id, mtime, tail_state):
    warm_info = _WARM_POOL.info(entry_id)
    if warm_info:
        return ("running", True) if warm_info.get("busy") else ("idle", False)
    if _claude_active_pid(entry_id):
        return "running", True
    if tail_state == "idle":
        return "idle", False
    age = max(0.0, _utcnow().timestamp() - mtime)
    if age < RUNNING_RECENT_SECONDS:
        return "running", False
    return "idle", False


def _scan_claude_file_with_events(path):
    """Read head/tail of a native transcript to build its listing entry + per-message usage records."""
    if not isinstance(path, pathlib.Path):
        path = pathlib.Path(path)
    try:
        stat = path.stat()
    except OSError:
        return None, []
    cache_key = (stat.st_mtime, stat.st_size)
    cached = _scan_cache.get(str(path))
    if cached and cached[0] == cache_key and len(cached) == 4:
        _, base_entry, usage_events, tail_state = cached
        entry = dict(base_entry)
        status, can_stop = _resolve_claude_status(entry["id"], stat.st_mtime, tail_state)
        entry["status"] = status
        entry["can_stop"] = can_stop
        return entry, usage_events
    with path.open("rb") as handle:
        head = handle.read(HEAD_BYTES)
    tail = _tail_bytes(path, TAIL_BYTES)
    session_id = None
    cwd = None
    model = None
    label = None
    custom_title = None
    started_at = None
    last_ts = None
    tail_state = None
    last_assistant_text = ""
    rate_limit_hit = False
    usage_records = {}
    ctx_usage_records = {}
    saw_compaction = False
    compaction_count = 0
    last_compacted_at = None
    count_head_compactions = stat.st_size >= (HEAD_BYTES + TAIL_BYTES)
    guardrail_role = None

    for obj in _iter_json_lines(head):
        if session_id is None and isinstance(obj.get("sessionId"), str):
            session_id = obj["sessionId"]
        if cwd is None and isinstance(obj.get("cwd"), str):
            cwd = obj["cwd"]
        if obj.get("type") == "custom-title" and isinstance(obj.get("customTitle"), str):
            custom_title = obj["customTitle"]
        elif custom_title is None and obj.get("type") == "agent-name" and isinstance(obj.get("agentName"), str):
            custom_title = obj["agentName"]
        if label is None:
            if (
                guardrail_role is None
                and obj.get("type") == "user"
                and not obj.get("isMeta")
                and not obj.get("isCompactSummary")
                and isinstance(obj.get("message"), dict)
            ):
                guardrail_role = _guardrail_role_hint(_user_text_of(obj["message"]))
            candidate = _first_user_prompt(obj)
            if candidate:
                label = candidate
        if started_at is None:
            started_at = _claude_line_ts(obj)
        if obj.get("type") == "assistant" and isinstance(obj.get("message"), dict):
            head_txt = _assistant_text_of(obj["message"])
            if head_txt and head_txt.strip():
                last_assistant_text = head_txt
        _record_message_usage(usage_records, obj)
        if count_head_compactions:
            if obj.get("type") == "system" and obj.get("subtype") == "compact_boundary":
                ctx_usage_records.clear()
                saw_compaction = True
                compaction_count += 1
                cts = _claude_line_ts(obj)
                if cts:
                    last_compacted_at = cts
            else:
                _record_message_usage(ctx_usage_records, obj)

    if stat.st_size <= TAIL_BYTES:
        ctx_usage_records.clear()
    for obj in _iter_json_lines(tail):
        ts = _claude_line_ts(obj)
        if ts:
            last_ts = ts
        t = obj.get("type")
        if t == "custom-title" and isinstance(obj.get("customTitle"), str):
            custom_title = obj["customTitle"]
        elif t == "agent-name" and isinstance(obj.get("agentName"), str) and not custom_title:
            custom_title = obj["agentName"]
        if model is None and t == "assistant":
            message = obj.get("message")
            if isinstance(message, dict) and isinstance(message.get("model"), str):
                model = message["model"]
        if t == "system" and obj.get("subtype") in ("stop_hook_summary", "turn_duration"):
            tail_state = "idle"
        elif t == "assistant" and isinstance(obj.get("message"), dict):
            sr = obj["message"].get("stop_reason")
            if sr == "end_turn":
                tail_state = "idle"
            elif sr == "tool_use":
                tail_state = "busy"
        elif t in ("user", "api-request", "api-request-blob", "queue-operation"):
            tail_state = "busy"
        if session_id is None and isinstance(obj.get("sessionId"), str):
            session_id = obj["sessionId"]
        if cwd is None and isinstance(obj.get("cwd"), str):
            cwd = obj["cwd"]
        if obj.get("isApiErrorMessage") or obj.get("error"):
            err_txt = _coerce_text(obj.get("message") or obj.get("error") or "")
            if _RATE_LIMIT_RE.search(err_txt):
                rate_limit_hit = True
        elif t == "assistant" and isinstance(obj.get("message"), dict):
            msg_txt = _assistant_text_of(obj["message"])
            if msg_txt and msg_txt.strip():
                last_assistant_text = msg_txt
            raw_msg_txt = msg_txt or _coerce_text(obj["message"].get("content") or "")
            if _RATE_LIMIT_RE.search(raw_msg_txt) and len(raw_msg_txt) < 320:
                rate_limit_hit = True
        _record_message_usage(usage_records, obj)
        if t == "system" and obj.get("subtype") == "compact_boundary":
            ctx_usage_records.clear()
            saw_compaction = True
            compaction_count += 1
            if ts:
                last_compacted_at = ts
        else:
            _record_message_usage(ctx_usage_records, obj)

    if label is None and stat.st_size > HEAD_BYTES:
        with path.open("rb") as handle:
            handle.seek(HEAD_BYTES)
            window = handle.read(LABEL_SEARCH_BYTES - HEAD_BYTES)
        window = window.split(b"\n", 1)[1] if b"\n" in window else b""
        for obj in _iter_json_lines(window):
            if obj.get("type") == "custom-title" and isinstance(obj.get("customTitle"), str):
                custom_title = obj["customTitle"]
            if label is None:
                candidate = _first_user_prompt(obj)
                if candidate:
                    label = candidate
                    break

    try:
        rel, root_tag = _transcript_rel(path)
    except LookupError:
        return None, []
    encoded = encode_transcript_id(rel, root_tag)
    is_subagent = "subagents" in path.parts
    parent_session_id = path.parent.parent.name if is_subagent and len(path.parts) >= 3 else None
    if session_id is None and not is_subagent and _UUID_RE.match(path.stem):
        session_id = path.stem
    raw_label = custom_title or label or path.stem
    _, git_branch = _git_branch_for(cwd)
    role = _detect_role(
        "claude",
        label or "",
        custom_title=custom_title or "",
        explicit_role=(guardrail_role if not custom_title else None),
        is_subagent=is_subagent,
        git_branch=git_branch,
    )
    display_title = _smart_title(custom_title or "", label or "", role, fallback_id=path.stem, git_branch=git_branch)
    sampled = stat.st_size > (HEAD_BYTES + TAIL_BYTES)
    acc_usage, _first_ev_ts = _sum_usage_records(usage_records)
    usage_events = list(usage_records.values())
    has_fallback_credit = any((len(r) >= 6 and r[5]) for r in usage_events)
    stats = _compute_usage_stats(model, model, acc_usage, sampled=sampled)
    if ctx_usage_records:
        ctx_tokens = _last_turn_context_tokens(ctx_usage_records)
    elif saw_compaction:
        ctx_tokens = 0
    else:
        ctx_tokens = _last_turn_context_tokens(usage_events)
    _attach_context_stats(stats, model, model, ctx_tokens)

    base_entry = {
        "id": "claude:" + encoded,
        "source": "claude",
        "run_id": None,
        "session_id": session_id,
        "parent_session_id": parent_session_id,
        "parent_id": None,
        "sender": None,
        "role": role,
        "label": raw_label,
        "display_title": display_title,
        "model": model,
        "resolved_model": model,
        "cwd": cwd,
        "permission_mode": None,
        "effort": None,
        "status": "idle",
        "is_warm": False,
        "warm_turns": 0,
        "started_at": started_at or _iso(datetime.datetime.fromtimestamp(stat.st_ctime, datetime.timezone.utc)),
        "updated_at": last_ts or _iso(datetime.datetime.fromtimestamp(stat.st_mtime, datetime.timezone.utc)),
        "finished_at": None,
        "duration_s": None,
        "exit_code": None,
        "usage": None,
        "stats": stats,
        "uses_claude_model": bool(
            (stats.get("is_subscription") or ("claude" in str(model or "").lower()))
            and not str(model or "").lower().startswith("openrouter/")
        ),
        "has_fallback_credit": has_fallback_credit,
        "rate_limit_hit": rate_limit_hit,
        "rate_limit_mtime": stat.st_mtime if rate_limit_hit else None,
        "is_subagent": is_subagent,
        "compaction_count": compaction_count,
        "last_compacted_at": last_compacted_at,
        "has_pending_compaction": False,
        "last_assistant_snippet": _extract_assistant_snippet(last_assistant_text),
        "can_reply": bool(session_id and cwd),
        "can_stop": False,
    }
    _scan_cache[str(path)] = (cache_key, base_entry, usage_events, tail_state)
    entry = dict(base_entry)
    warm_info = _WARM_POOL.info(entry["id"])
    if warm_info:
        entry["is_warm"] = True
        entry["warm_turns"] = int(warm_info.get("turns") or 0)
    status, can_stop = _resolve_claude_status(entry["id"], stat.st_mtime, tail_state)
    entry["status"] = status
    entry["can_stop"] = can_stop
    return entry, usage_events


def _scan_claude_file(path):
    entry, _usage_events = _scan_claude_file_with_events(path)
    return entry


def _list_claude_sessions():
    sessions = []
    if not _has_claude_projects_root():
        return sessions
    cutoff = _utcnow().timestamp() - CLAUDE_WINDOW_HOURS * 3600
    candidates = [(mtime, pathlib.Path(path)) for mtime, path, _size in _walk_transcripts() if mtime >= cutoff]
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _mtime, path in candidates[:MAX_CLAUDE_SESSIONS]:
        entry = _scan_claude_file(path)
        if entry:
            sessions.append(entry)
    return sessions


_BRANCH_CACHE = {}
_PR_CACHE = {}
_PR_INFLIGHT = set()
_PR_LOCK = threading.Lock()
_BRANCH_TTL_SECONDS = 15.0
_PR_TTL_SECONDS = 60.0


def _find_git_info(cwd):
    """Locate (repo_root_path, git_dir_path) for cwd by walking parents; returns (None, None) if not git."""
    if not cwd:
        return None, None
    try:
        cur = pathlib.Path(cwd).expanduser()
        if cur.is_file():
            cur = cur.parent
    except OSError:
        return None, None
    for _ in range(10):
        dotgit = cur / ".git"
        try:
            if dotgit.is_dir():
                return cur, dotgit
            if dotgit.is_file():
                text = dotgit.read_text(encoding="utf-8", errors="replace").strip()
                if text.lower().startswith("gitdir:"):
                    raw_gd = text.split(":", 1)[1].strip()
                    gd = pathlib.Path(raw_gd)
                    if not gd.is_absolute():
                        gd = (cur / gd).resolve()
                    return cur, gd
        except OSError:
            return None, None
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None, None


def _git_branch_for(cwd):
    """Return (repo_root_str, branch_name) for cwd without spawning git, cached briefly."""
    if not cwd:
        return None, None
    key = os.path.normcase(os.path.normpath(str(cwd)))
    now = time.time()
    cached = _BRANCH_CACHE.get(key)
    if cached and (now - cached[0]) < _BRANCH_TTL_SECONDS:
        return cached[1], cached[2]
    root, git_dir = _find_git_info(cwd)
    branch = None
    if git_dir is not None:
        head_file = git_dir / "HEAD"
        try:
            head_txt = head_file.read_text(encoding="utf-8", errors="replace").strip()
            if head_txt.startswith("ref: refs/heads/"):
                branch = head_txt[len("ref: refs/heads/"):].strip() or None
        except OSError:
            branch = None
    root_str = str(root) if root is not None else None
    _BRANCH_CACHE[key] = (now, root_str, branch)
    return root_str, branch


def _summarize_pr_ci(rollup):
    if not isinstance(rollup, list) or not rollup:
        return "none"
    has_pending = False
    for check in rollup:
        if not isinstance(check, dict):
            continue
        concl = str(check.get("conclusion") or "").upper()
        state = str(check.get("state") or "").upper()
        status = str(check.get("status") or "").upper()
        if concl in ("FAILURE", "ERROR", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "CANCELLED") or state in ("FAILURE", "ERROR"):
            return "fail"
        if status in ("QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED") or state in ("PENDING", "EXPECTED"):
            has_pending = True
    return "pending" if has_pending else "pass"


def _fetch_repo_prs_sync(repo_root):
    by_branch = {}
    try:
        kwargs = {
            "cwd": repo_root,
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 12,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(
            [
                "gh", "pr", "list",
                "--state", "all",
                "--limit", "40",
                "--json", "number,title,state,isDraft,headRefName,url,statusCheckRollup,labels,mergedAt,updatedAt",
            ],
            **kwargs,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            rows = json.loads(proc.stdout)
            if isinstance(rows, list):
                for pr in rows:
                    if not isinstance(pr, dict):
                        continue
                    branch = pr.get("headRefName")
                    if not branch:
                        continue
                    raw_labels = pr.get("labels") or []
                    labels = [
                        str(lbl.get("name") or "").strip()
                        for lbl in raw_labels
                        if isinstance(lbl, dict) and str(lbl.get("name") or "").strip()
                    ]
                    entry = {
                        "number": pr.get("number"),
                        "title": pr.get("title") or "",
                        "state": str(pr.get("state") or "").upper(),
                        "is_draft": bool(pr.get("isDraft")),
                        "ci": _summarize_pr_ci(pr.get("statusCheckRollup")),
                        "url": pr.get("url") or "",
                        "head_ref": branch,
                        "labels": labels,
                        "merged_at": pr.get("mergedAt") or None,
                        "updated_at": pr.get("updatedAt") or None,
                    }
                    prev = by_branch.get(branch)
                    if prev is None or (entry["state"] == "OPEN" and prev["state"] != "OPEN") or (
                        entry["state"] == prev["state"] and (entry["number"] or 0) > (prev["number"] or 0)
                    ):
                        by_branch[branch] = entry
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return by_branch


def _refresh_pr_cache_async(repo_root):
    if not repo_root:
        return
    key = os.path.normcase(_repo_root(repo_root) or os.path.normpath(repo_root))
    with _PR_LOCK:
        if key in _PR_INFLIGHT:
            return
        _PR_INFLIGHT.add(key)

    def worker():
        by_branch = {}
        try:
            by_branch = _fetch_repo_prs_sync(repo_root)
        finally:
            with _PR_LOCK:
                prev_entry = _PR_CACHE.get(key)
                if by_branch or prev_entry is None:
                    _PR_CACHE[key] = (time.time(), by_branch)
                else:
                    _PR_CACHE[key] = (time.time(), prev_entry[1])
                _PR_INFLIGHT.discard(key)

    threading.Thread(target=worker, name="wolfeden-pr-refresh", daemon=True).start()


def _collect_all_cached_prs(default_cwd=""):
    """Return list of PR dicts from _PR_CACHE (fetching default_cwd synchronously if cache is empty)."""
    with _PR_LOCK:
        empty = len(_PR_CACHE) == 0
    if empty and default_cwd and pathlib.Path(default_cwd).is_dir():
        root_str, _ = _git_branch_for(default_cwd)
        target = root_str or default_cwd
        key = os.path.normcase(_repo_root(target) or os.path.normpath(target))
        by_branch = _fetch_repo_prs_sync(target)
        with _PR_LOCK:
            _PR_CACHE[key] = (time.time(), by_branch)
    out = []
    seen_urls = set()
    with _PR_LOCK:
        entries = list(_PR_CACHE.values())
    for _ts, by_branch in entries:
        for branch, pr in (by_branch or {}).items():
            url = pr.get("url") or ""
            if url and url in seen_urls:
                continue
            if url:
                seen_urls.add(url)
            item = dict(pr)
            if not item.get("head_ref"):
                item["head_ref"] = branch
            out.append(item)
    return out


def _attach_git_pr(entry):
    cwd = entry.get("cwd")
    root_str, branch = _git_branch_for(cwd)
    entry["git_branch"] = branch
    entry["pr"] = None
    if not branch or branch in ("main", "master") or not root_str:
        return entry
    cache_key = os.path.normcase(_repo_root(cwd) or os.path.normpath(root_str))
    now = time.time()
    with _PR_LOCK:
        cached = _PR_CACHE.get(cache_key)
    if cached is None or (now - cached[0]) > _PR_TTL_SECONDS:
        _refresh_pr_cache_async(root_str)
    if cached and branch in cached[1]:
        entry["pr"] = dict(cached[1][branch])
    return entry


def _differentiate_alphas(sessions):
    """Ensure multiple Alpha threads sharing a title carry a repo, branch, or index tag."""
    groups = {}
    for s in sessions:
        if s.get("role") == "alpha":
            key = str(s.get("display_title") or "Wolfe").strip().lower()
            groups.setdefault(key, []).append(s)

    for group in groups.values():
        if len(group) <= 1:
            continue
        meta_tags = []
        for s in group:
            cwd = s.get("cwd") or ""
            root = _repo_root(cwd)
            repo_name = pathlib.Path(root).name if root else ""
            branch_tag = _short_branch_label(s.get("git_branch"))
            wt_raw = pathlib.Path(str(cwd)).name if cwd else ""
            wt_tag = re.sub(r"-[0-9a-f]{6}$", "", wt_raw) if wt_raw else ""
            if len(wt_tag) > 20:
                wt_tag = wt_tag[:18].rstrip("-_") + ".."
            meta_tags.append((s, repo_name, branch_tag, wt_tag))

        distinct_repos = {r for _, r, _, _ in meta_tags if r}
        distinct_branches = {b for _, _, b, _ in meta_tags if b}
        distinct_wt = {w for _, _, _, w in meta_tags if w}
        use_repo = len(distinct_repos) > 1
        use_branch = len(distinct_branches) > 1
        use_wt = len(distinct_wt) > 1

        proposed = []
        for s, repo_name, branch_tag, wt_tag in meta_tags:
            if use_repo and use_branch and repo_name and branch_tag:
                same_repo_branches = {b for _, r2, b, _ in meta_tags if r2 == repo_name and b}
                diff = ("%s / %s" % (repo_name, branch_tag)) if len(same_repo_branches) > 1 else repo_name
            elif use_repo and repo_name:
                diff = repo_name
            elif use_branch and branch_tag:
                diff = branch_tag
            elif use_wt and wt_tag:
                diff = wt_tag
            else:
                diff = branch_tag or repo_name or wt_tag
            proposed.append((s, diff))

        counts = {}
        for _, d in proposed:
            if d:
                counts[d] = counts.get(d, 0) + 1
        seen_idx = {}
        fallback_num = 1
        for s, d in proposed:
            base = s.get("display_title") or "Wolfe"
            if d and counts.get(d, 0) == 1:
                s["display_title"] = "%s · %s" % (base, d)
            elif d:
                seen_idx[d] = seen_idx.get(d, 0) + 1
                s["display_title"] = "%s · %s #%d" % (base, d, seen_idx[d])
            else:
                s["display_title"] = "%s · #%d" % (base, fallback_num)
                fallback_num += 1


def _is_ephemeral_council_prompt(label):
    return _agy_store.is_council_internal_prompt(label)


def _weekly_limit_for_platform(platform, sg=None, cfg=None):
    """Return (weekly_limit_usd, is_calibrated) for claude, antigravity, or codex subscriptions."""
    sg_d = sg if isinstance(sg, dict) else {}
    cfg_d = cfg if isinstance(cfg, dict) else {}
    plat = str(platform or "claude").strip().lower()
    if plat == "claude":
        try:
            sd_pct = float(sg_d.get("seven_day_pct")) if sg_d.get("seven_day_pct") is not None else None
        except (TypeError, ValueError):
            sd_pct = None
        try:
            wk_usd = float(sg_d.get("weekly_claude_usd") or 0.0)
        except (TypeError, ValueError):
            wk_usd = 0.0
        if sg_d.get("quota_live") and sd_pct is not None and sd_pct >= 5.0 and wk_usd > 0.0:
            implied = wk_usd / (sd_pct / 100.0)
            if implied >= 15.0:
                return round(implied, 2), True
        raw_lim = sg_d.get("weekly_limit_usd")
        if raw_lim is None:
            raw_lim = cfg_d.get("claude_weekly_limit_usd", DEFAULT_CLAUDE_WEEKLY_LIMIT_USD)
        try:
            val = float(raw_lim)
        except (TypeError, ValueError):
            val = DEFAULT_CLAUDE_WEEKLY_LIMIT_USD
        return (val if val > 0 else DEFAULT_CLAUDE_WEEKLY_LIMIT_USD), False
    if plat == "antigravity" or plat == "codex":
        default_lim = DEFAULT_ANTIGRAVITY_WEEKLY_LIMIT_USD if plat == "antigravity" else DEFAULT_CODEX_WEEKLY_LIMIT_USD
        # Calibrate the weekly cap from live quota when a hint carries it: either the
        # compact form _compute_platform_cloud_usage builds
        # ({"quota_live", "seven_day_pct", "weekly_usd"}) or a full spend_guard whose
        # cloud_usage entry for this platform is live.
        sd_pct = None
        wk_usd = 0.0
        live_hint = False
        cu_map = sg_d.get("cloud_usage") if isinstance(sg_d.get("cloud_usage"), dict) else {}
        plat_cu = cu_map.get(plat) if isinstance(cu_map.get(plat), dict) else {}
        if plat_cu:
            live_hint = bool(plat_cu.get("is_live"))
            raw_pct = plat_cu.get("total_weekly_pct")
            try:
                sd_pct = float(raw_pct) if raw_pct is not None else None
            except (TypeError, ValueError):
                sd_pct = None
            try:
                wk_usd = float(plat_cu.get("weekly_usd") or 0.0)
            except (TypeError, ValueError):
                wk_usd = 0.0
        else:
            live_hint = bool(sg_d.get("quota_live"))
            try:
                sd_pct = float(sg_d.get("seven_day_pct")) if sg_d.get("seven_day_pct") is not None else None
            except (TypeError, ValueError):
                sd_pct = None
            try:
                wk_usd = float(sg_d.get("weekly_usd") or 0.0)
            except (TypeError, ValueError):
                wk_usd = 0.0
        if live_hint and sd_pct is not None and sd_pct >= 5.0 and wk_usd > 0.0:
            implied = wk_usd / (sd_pct / 100.0)
            if implied >= 15.0:
                return round(implied, 2), True
        raw_lim = cfg_d.get("%s_weekly_limit_usd" % plat, default_lim)
        try:
            val = float(raw_lim)
        except (TypeError, ValueError):
            val = default_lim
        return (val if val > 0 else default_lim), False
    return DEFAULT_CLAUDE_WEEKLY_LIMIT_USD, False


CLOUD_PLAN_PLATFORMS = ("claude", "antigravity", "codex")


def _compute_platform_cloud_usage(
    usage_24h=None,
    usage_7d=None,
    quota=None,
    cfg=None,
    now_epoch=None,
    extra_sessions=None,
    provider_quotas=None,
):
    """Per-platform (claude/antigravity/codex) cloud spend and 100%-of-weekly-cap burn-date projection."""
    now = time.time() if now_epoch is None else float(now_epoch)
    now_dt = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    now_iso = _iso(now_dt)
    cfg_d = cfg if isinstance(cfg, dict) else {}
    quota_d = quota if isinstance(quota, dict) else {}

    def _report_platform_usd(report, plat):
        if not isinstance(report, dict):
            return 0.0
        summary = report.get("summary") or {}
        by_model = report.get("by_model") or []
        bm_sum = 0.0
        for row in by_model:
            if not isinstance(row, dict):
                continue
            if row.get("is_local"):
                continue
            fam = str(row.get("family") or _model_family(row.get("model") or "")).strip().lower()
            if fam != plat:
                continue
            if plat == "claude" and row.get("is_subscription") is False:
                continue
            bm_sum += max(0.0, float(row.get("est_cost_usd") or 0.0))
        if plat == "claude":
            sum_val = max(0.0, float(summary.get("claude_api_equiv_usd") or 0.0))
        else:
            sum_val = max(0.0, float(summary.get("%s_api_equiv_usd" % plat) or 0.0))
        return max(sum_val, bm_sum)

    report_24h_usd = {plat: _report_platform_usd(usage_24h, plat) for plat in CLOUD_PLAN_PLATFORMS}
    report_7d_usd = {plat: _report_platform_usd(usage_7d, plat) for plat in CLOUD_PLAN_PLATFORMS}

    sess_7d_usd = {plat: 0.0 for plat in CLOUD_PLAN_PLATFORMS}
    sess_24h_usd = {plat: 0.0 for plat in CLOUD_PLAN_PLATFORMS}
    if extra_sessions is not None:
        try:
            session_list = list(extra_sessions)
        except TypeError:
            session_list = []
        # A harness agy_cli run owns the native Antigravity transcript(s) it drove:
        # _compute_spend_guard passes both stores, so the same conversation would be
        # counted twice. Collect every session id the harness entries own (including
        # prior/compacted conversations and the local_ alias form) first.
        owned_sids = set()
        for s in session_list:
            if isinstance(s, dict) and s.get("source") == "harness":
                for cand in (s.get("session_id"), s.get("agy_conversation_id"), *(s.get("prior_session_ids") or ())):
                    if isinstance(cand, str) and cand.strip():
                        val = cand.strip()
                        owned_sids.add(val)
                        if val.startswith("local_") and len(val) > 6:
                            owned_sids.add(val[6:])
        for s in session_list:
            if not isinstance(s, dict):
                continue
            if s.get("source") in ("antigravity", "claude") and not s.get("is_subagent"):
                raw_sid = str(s.get("session_id") or "").strip()
                if raw_sid and (
                    raw_sid in owned_sids
                    or (raw_sid.startswith("local_") and raw_sid[6:] in owned_sids)
                ):
                    continue
            st = s.get("stats") if isinstance(s.get("stats"), dict) else {}
            b_src = str(s.get("billing_source") or "").strip().lower()
            if not b_src:
                b_src, _ = _session_billing_info(s)
            if b_src != "plan" or st.get("is_local") or s.get("has_fallback_credit"):
                continue
            hint = " ".join(
                str(s.get(k) or "")
                for k in ("provider_id", "billing_label", "model", "resolved_model", "actual_model", "source")
            ).lower()
            if "antigravity" in hint or "gemini" in hint:
                plat = "antigravity"
            elif "codex" in hint or "gpt-" in hint or "openai" in hint:
                plat = "codex"
            else:
                plat = "claude"
            est_usd = float(st.get("est_cost_usd") or 0.0)
            if s.get("source") == "antigravity" and est_usd == 0 and int(st.get("total_tokens") or 0) > 0:
                calc = _compute_usage_stats(
                    s.get("model") or "antigravity-pro",
                    s.get("resolved_model"),
                    {
                        "input_tokens": int(st.get("input_tokens") or 0),
                        "cache_read_input_tokens": int(st.get("cache_read_tokens") or 0),
                        "cache_creation_input_tokens": int(st.get("cache_write_tokens") or 0),
                        "output_tokens": int(st.get("output_tokens") or 0),
                    },
                )
                est_usd = float(calc.get("est_cost_usd") or 0.0)
            if est_usd <= 0:
                continue
            ts = _parse_ts(s.get("updated_at")) or _parse_ts(s.get("started_at"))
            if ts is None:
                continue
            age_s = now - ts.timestamp()
            if age_s <= 7 * 86400.0:
                sess_7d_usd[plat] += est_usd
            if age_s <= 86400.0:
                sess_24h_usd[plat] += est_usd

    pq_map = provider_quotas if isinstance(provider_quotas, dict) else {}

    out = {}
    for plat in CLOUD_PLAN_PLATFORMS:
        usd_7d = max(report_7d_usd[plat], sess_7d_usd[plat])
        usd_24h = max(report_24h_usd[plat], sess_24h_usd[plat])
        pq_raw = pq_map.get(plat)
        pq = pq_raw if isinstance(pq_raw, dict) else {}
        if plat == "claude":
            live_avail = bool(quota_d.get("live_available")) and quota_d.get("seven_day_pct") is not None
            sg_hint = {
                "quota_live": live_avail,
                "seven_day_pct": quota_d.get("seven_day_pct"),
                "weekly_claude_usd": usd_7d,
            }
            limit_usd, is_calibrated = _weekly_limit_for_platform("claude", sg=sg_hint, cfg=cfg_d)
            resets_at = str(quota_d.get("seven_day_resets_at") or "").strip() or None
            if live_avail:
                total_weekly_pct = round(max(0.0, float(quota_d["seven_day_pct"])), 1)
                is_live = True
                q_src = str(quota_d.get("source") or "claude_oauth").strip()
                source = q_src
                if q_src == "claude_oauth":
                    source_label = "live OAuth"
                elif q_src == "claude_statusline":
                    source_label = "live status hook"
                elif q_src == "claude_desktop":
                    source_label = "Claude Desktop live"
                else:
                    source_label = str(quota_d.get("source_label") or "live")
            else:
                total_weekly_pct = round((usd_7d / limit_usd) * 100.0, 1) if limit_usd > 0 else 0.0
                is_live = False
                source = "estimated"
                source_label = "est. $%.0f/wk cap" % limit_usd
            five_hour_pct = quota_d.get("five_hour_pct")
            five_hour_resets_at = quota_d.get("five_hour_resets_at")
            window_label = "7d"
            plan_type = str(quota_d.get("subscription_type") or "")
            quota_error = None
            quota_hint = str(quota_d.get("hint") or "")
        else:
            # Antigravity / Codex: a live provider-quota reading calibrates the cap and
            # replaces the $-based estimate; anything else keeps the exact $ fallback.
            active_metric = None
            if pq.get("live_available"):
                if pq.get("seven_day_pct") is not None:
                    active_metric = {
                        "used_pct": pq.get("seven_day_pct"),
                        "resets_at": pq.get("seven_day_resets_at"),
                        "window_label": "7d",
                    }
                else:
                    pw = pq.get("primary_window")
                    if isinstance(pw, dict) and pw.get("used_pct") is not None:
                        active_metric = {
                            "used_pct": pw.get("used_pct"),
                            "resets_at": pw.get("resets_at"),
                            "window_label": str(pw.get("window_label") or ""),
                        }
            if active_metric is not None:
                try:
                    used_metric_pct = round(max(0.0, float(active_metric["used_pct"])), 1)
                except (TypeError, ValueError):
                    used_metric_pct = 0.0
                sg_hint = (
                    {
                        "quota_live": True,
                        "seven_day_pct": used_metric_pct,
                        "weekly_usd": usd_7d,
                    }
                    if pq.get("seven_day_pct") is not None
                    else None
                )
                limit_usd, is_calibrated = _weekly_limit_for_platform(plat, sg=sg_hint, cfg=cfg_d)
                total_weekly_pct = used_metric_pct
                resets_at = str(active_metric["resets_at"] or "").strip() or None
                is_live = True
                source = str(pq.get("source") or ("agy_cli" if plat == "antigravity" else "codex_oauth"))
                source_label = str(
                    pq.get("source_label")
                    or ("Antigravity Live (agy CLI)" if plat == "antigravity" else "Codex Live (OAuth)")
                )
                five_hour_pct = pq.get("five_hour_pct")
                five_hour_resets_at = pq.get("five_hour_resets_at")
                window_label = active_metric["window_label"] or "7d"
                plan_type = str(pq.get("plan_type") or "")
                quota_error = pq.get("error")
                quota_hint = str(pq.get("hint") or "")
            else:
                limit_usd, is_calibrated = _weekly_limit_for_platform(plat, sg=None, cfg=cfg_d)
                total_weekly_pct = round((usd_7d / limit_usd) * 100.0, 1) if limit_usd > 0 else 0.0
                resets_at = None
                is_live = False
                source = "estimated"
                source_label = "est. $%.0f/wk cap" % limit_usd
                five_hour_pct = None
                five_hour_resets_at = None
                window_label = "7d"
                plan_type = str(pq.get("plan_type") or "")
                quota_error = pq.get("error")
                quota_hint = str(pq.get("hint") or "")

        if limit_usd > 0 and usd_24h > 0:
            pace_24h = (usd_24h / limit_usd) * 100.0
        else:
            pace_24h = 0.0
        if total_weekly_pct > 0:
            pace_7d = total_weekly_pct / 7.0
        elif limit_usd > 0 and usd_7d > 0:
            pace_7d = (usd_7d / limit_usd) * 100.0 / 7.0
        else:
            pace_7d = 0.0

        if pace_24h >= 0.01:
            burn_rate = round(pace_24h, 2)
            burn_rate_source = "24h"
        elif pace_7d >= 0.01:
            burn_rate = round(pace_7d, 2)
            burn_rate_source = "7d"
        else:
            burn_rate = 0.0
            burn_rate_source = "none"

        if total_weekly_pct >= 100.0:
            est_burn_100_status = "reached"
            est_burn_100_at = now_iso
            days_to_100 = 0.0
        elif burn_rate > 0.0:
            days_left = (100.0 - total_weekly_pct) / burn_rate
            if days_left > 3650.0 or not math.isfinite(days_left):
                est_burn_100_status = "idle"
                est_burn_100_at = None
                days_to_100 = None
            else:
                est_dt = now_dt + datetime.timedelta(days=days_left)
                est_burn_100_status = "projected"
                est_burn_100_at = _iso(est_dt)
                days_to_100 = round(days_left, 2)
        else:
            est_burn_100_status = "idle"
            est_burn_100_at = None
            days_to_100 = None

        hits_before_reset = None
        if resets_at and est_burn_100_at:
            r_dt = _parse_ts(resets_at)
            e_dt = _parse_ts(est_burn_100_at)
            if r_dt is not None and e_dt is not None:
                hits_before_reset = bool(e_dt < r_dt)

        out[plat] = {
            "platform": plat,
            "total_weekly_pct": total_weekly_pct,
            "weekly_usd": round(usd_7d, 2),
            "daily_usd": round(usd_24h, 2),
            "weekly_limit_usd": round(limit_usd, 2),
            "weekly_limit_calibrated": bool(is_calibrated),
            "resets_at": resets_at,
            "burn_rate_pct_per_day": burn_rate,
            "burn_rate_source": burn_rate_source,
            "est_burn_100_at": est_burn_100_at,
            "est_burn_100_status": est_burn_100_status,
            "days_to_100": days_to_100,
            "hits_before_reset": hits_before_reset,
            "source": source,
            "source_label": source_label,
            "is_live": is_live,
            "five_hour_pct": five_hour_pct,
            "five_hour_resets_at": five_hour_resets_at,
            "window_label": window_label,
            "plan_type": plan_type,
            "quota_error": quota_error,
            "quota_hint": quota_hint,
        }
    return out


def _attach_plan_quota_stats(session, sg=None, cfg=None):
    """Attach canonical cost_mode ('plan'|'api'|'local'), plan_platform, and weekly_limit_pct to session['stats']."""
    if not isinstance(session, dict):
        return session
    st = session.get("stats")
    if not isinstance(st, dict):
        st = {}
        session["stats"] = st

    if session.get("source") == "antigravity" and int(st.get("total_tokens") or 0) > 0 and not float(st.get("est_cost_usd") or 0.0):
        calc = _compute_usage_stats(
            session.get("model") or "antigravity-pro",
            session.get("resolved_model"),
            {
                "input_tokens": int(st.get("input_tokens") or 0),
                "cache_read_input_tokens": int(st.get("cache_read_tokens") or 0),
                "cache_creation_input_tokens": int(st.get("cache_write_tokens") or 0),
                "output_tokens": int(st.get("output_tokens") or 0),
            },
        )
        st["est_cost_usd"] = calc.get("est_cost_usd", 0.0)

    b_src = str(session.get("billing_source") or "").strip().lower()
    if b_src == "local" or st.get("is_local"):
        cost_mode = "local"
    elif b_src == "plan" or (not b_src and st.get("is_subscription") and not session.get("has_fallback_credit")):
        cost_mode = "plan"
    else:
        cost_mode = "api"

    hint = " ".join(
        str(session.get(k) or "")
        for k in ("provider_id", "billing_label", "model", "resolved_model", "actual_model", "source")
    ).lower()
    if "antigravity" in hint or "gemini" in hint:
        plan_platform = "antigravity"
    elif "codex" in hint or "gpt-" in hint or "openai" in hint:
        plan_platform = "codex"
    else:
        plan_platform = "claude"

    limit_usd, calibrated = _weekly_limit_for_platform(plan_platform, sg=sg, cfg=cfg)
    est_usd = float(st.get("est_cost_usd") or 0.0)
    st["cost_mode"] = cost_mode
    st["plan_platform"] = plan_platform
    st["weekly_limit_usd"] = round(limit_usd, 2)
    st["weekly_limit_calibrated"] = bool(calibrated)
    st["weekly_limit_pct"] = round((est_usd / limit_usd) * 100.0, 2) if (cost_mode == "plan" and limit_usd > 0) else None

    if cost_mode == "plan":
        sg_d = sg if isinstance(sg, dict) else {}
        cu_map = sg_d.get("cloud_usage") if isinstance(sg_d.get("cloud_usage"), dict) else {}
        plat_cu_raw = cu_map.get(plan_platform)
        plat_cu = plat_cu_raw if isinstance(plat_cu_raw, dict) else None
        chat_pct_raw = float(st.get("weekly_limit_pct") or 0.0)
        current_pct = round(max(0.0, min(100.0, chat_pct_raw)), 2)
        if plat_cu is not None and plat_cu.get("total_weekly_pct") is not None:
            raw_total = float(plat_cu["total_weekly_pct"])
        elif plan_platform == "claude" and sg_d.get("weekly_pct") is not None:
            raw_total = float(sg_d["weekly_pct"])
        else:
            raw_total = current_pct
        effective_total = round(max(current_pct, min(100.0, max(0.0, raw_total))), 2)
        other_pct = round(max(0.0, effective_total - current_pct), 2)
        remaining_pct = round(max(0.0, 100.0 - effective_total), 2)

        if plat_cu:
            burn_rate = round(float(plat_cu.get("burn_rate_pct_per_day") or 0.0), 2)
            est_status = str(plat_cu.get("est_burn_100_status") or "idle")
            est_at = plat_cu.get("est_burn_100_at")
            resets_at = plat_cu.get("resets_at")
            hits_before_reset = plat_cu.get("hits_before_reset")
            src = str(plat_cu.get("source") or "estimated")
            src_label = str(plat_cu.get("source_label") or ("est. $%.0f/wk cap" % limit_usd))
            is_live = bool(plat_cu.get("is_live"))
            q_five_h_pct = plat_cu.get("five_hour_pct")
            q_five_h_resets = plat_cu.get("five_hour_resets_at")
            q_window_label = str(plat_cu.get("window_label") or "")
            q_quota_hint = str(plat_cu.get("quota_hint") or "")
        else:
            burn_rate = 0.0
            est_status = "idle"
            est_at = None
            resets_at = sg_d.get("seven_day_resets_at") if plan_platform == "claude" else None
            hits_before_reset = None
            src = "estimated"
            src_label = "est. $%.0f/wk cap" % limit_usd
            is_live = False
            q_five_h_pct = None
            q_five_h_resets = None
            q_window_label = ""
            q_quota_hint = ""

        if effective_total >= 100.0 and est_status != "reached":
            est_status = "reached"
            if not est_at:
                est_at = _iso(_utcnow())
            if resets_at and hits_before_reset is None:
                r_dt = _parse_ts(resets_at)
                e_dt = _parse_ts(est_at)
                if r_dt is not None and e_dt is not None:
                    hits_before_reset = bool(e_dt < r_dt)

        st["cloud_total_weekly_pct"] = effective_total
        st["cloud_other_weekly_pct"] = other_pct
        st["cloud_remaining_pct"] = remaining_pct
        st["cloud_burn_rate_pct_per_day"] = burn_rate
        st["cloud_est_burn_100_at"] = est_at
        st["cloud_est_burn_100_status"] = est_status
        st["cloud_resets_at"] = resets_at
        st["cloud_hits_before_reset"] = hits_before_reset
        st["cloud_usage_source"] = src
        st["cloud_usage_source_label"] = src_label
        st["cloud_usage_is_live"] = is_live
        st["five_hour_pct"] = q_five_h_pct
        st["five_hour_resets_at"] = q_five_h_resets
        st["window_label"] = q_window_label
        st["quota_hint"] = q_quota_hint
    else:
        for stale_key in (
            "cloud_total_weekly_pct",
            "cloud_other_weekly_pct",
            "cloud_remaining_pct",
            "cloud_burn_rate_pct_per_day",
            "cloud_est_burn_100_at",
            "cloud_est_burn_100_status",
            "cloud_resets_at",
            "cloud_hits_before_reset",
            "cloud_usage_source",
            "cloud_usage_source_label",
            "cloud_usage_is_live",
            "five_hour_pct",
            "five_hour_resets_at",
            "window_label",
            "quota_hint",
        ):
            st.pop(stale_key, None)
    return session


_PARENT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,239}$")


def _clean_optional_parent_ref(val, field_name):
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError("invalid %s" % field_name)
    if len(val) > 512:
        raise ValueError("invalid %s" % field_name)
    if any(ord(ch) < 32 or ord(ch) == 127 or ch in ("\x85", "\u2028", "\u2029") for ch in val):
        raise ValueError("invalid %s" % field_name)
    cleaned = val.strip()
    if not cleaned:
        return None
    if not _PARENT_REF_RE.fullmatch(cleaned):
        raise ValueError("invalid %s" % field_name)
    return cleaned


def _safe_optional_parent_ref(val, self_id=None):
    try:
        cleaned = _clean_optional_parent_ref(val, "parent_id")
    except ValueError:
        return None
    if cleaned and self_id and cleaned == str(self_id):
        return None
    return cleaned


def _session_project_id(sess, thread_projects):
    if not isinstance(sess, dict) or not isinstance(thread_projects, dict) or not thread_projects:
        return None
    sid = sess.get("id")
    if sid:
        pid = thread_projects.get(str(sid))
        if pid:
            return pid
    for aid in (sess.get("alias_ids") or ()):
        if aid:
            pid = thread_projects.get(str(aid))
            if pid:
                return pid
    return None


def _resolve_session_project_id(session_or_id, thread_projects=None, *, _visited=None, _depth=0):
    """Resolve which project a session belongs to.

    Precedence:
    1. Explicit ``thread_projects`` mapping (``id`` and ``alias_ids``)
    2. Explicit ``project_id`` on the session dict
    3. Explicit ``project_id`` in the harness ``.meta.json`` on disk
    4. Inherited from explicit parent links (``parent_id`` when not a visual
       fallback, ``parent_session_id``, or ``rotated_from``) unless
       ``parent_detached`` is true, cycle-guarded and depth-bounded.
    """
    max_depth = 8
    if _depth > max_depth:
        return ""
    if _visited is None:
        _visited = set()

    sess = None
    tid = ""
    if isinstance(session_or_id, dict):
        sess = session_or_id
        tid = str(sess.get("id") or "").strip()
    else:
        tid = str(session_or_id or "").strip()
        if not tid:
            return ""

    if thread_projects is None:
        try:
            thread_projects = (_projects.load_projects_state() or {}).get("thread_projects") or {}
        except (OSError, ValueError, LookupError):
            thread_projects = {}

    if sess is not None:
        if isinstance(thread_projects, dict) and thread_projects:
            pid = _session_project_id(sess, thread_projects)
            if pid:
                return str(pid).strip()
        pid = str(sess.get("project_id") or "").strip()
        if pid:
            return pid
    else:
        if isinstance(thread_projects, dict) and thread_projects:
            pid = str(thread_projects.get(tid) or "").strip()
            if pid:
                return pid

    lookup_tid = tid
    if lookup_tid.startswith("local_") and ":" not in lookup_tid:
        lookup_tid = "harness:%s" % lookup_tid[6:]
        if isinstance(thread_projects, dict) and thread_projects:
            pid = str(thread_projects.get(lookup_tid) or "").strip()
            if pid:
                return pid

    disk_meta = None
    if lookup_tid.startswith("harness:"):
        run_id = lookup_tid.split(":", 1)[1]
        if run_id and "/" not in run_id and "\\" not in run_id and ".." not in run_id:
            try:
                meta_path, _ = _find_harness_files(run_id)
                if meta_path.is_file():
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        disk_meta = meta
                        pid = str(meta.get("project_id") or "").strip()
                        if pid:
                            return pid
            except (OSError, ValueError):
                pass

    if tid:
        _visited.add(tid)
    if lookup_tid and lookup_tid != tid:
        _visited.add(lookup_tid)

    # Never inherit across an explicit detach.
    if (sess is not None and sess.get("parent_detached")) or (
        isinstance(disk_meta, dict) and disk_meta.get("parent_detached")
    ):
        return ""

    # Collect explicit parent refs (never follow visual fallback parents).
    is_fallback = bool(sess is not None and sess.get("parent_is_fallback"))
    parent_refs = []

    def _add_ref(val):
        cleaned = _safe_optional_parent_ref(val, self_id=tid)
        if cleaned and ".." not in cleaned and cleaned not in parent_refs:
            parent_refs.append(cleaned)

    if sess is not None:
        if not is_fallback:
            _add_ref(sess.get("parent_id"))
        _add_ref(sess.get("parent_session_id"))
        _add_ref(sess.get("rotated_from"))
    if isinstance(disk_meta, dict):
        if not is_fallback:
            _add_ref(disk_meta.get("parent_id"))
        _add_ref(disk_meta.get("parent_session_id"))
        _add_ref(disk_meta.get("rotated_from"))

    for pref in parent_refs:
        if pref in _visited:
            continue
        has_prefix = (
            pref.startswith("harness:")
            or pref.startswith("claude:")
            or pref.startswith("antigravity:")
            or pref.startswith("local_")
        )
        if has_prefix:
            pid = _resolve_session_project_id(
                pref,
                thread_projects=thread_projects,
                _visited=_visited,
                _depth=_depth + 1,
            )
            if pid:
                return pid
            continue
        _visited.add(pref)
        if isinstance(thread_projects, dict) and thread_projects:
            for cand in (pref, "harness:%s" % pref, "claude:%s" % pref, "antigravity:%s" % pref):
                pid = str(thread_projects.get(cand) or "").strip()
                if pid:
                    return pid
        try:
            mp, _ = _find_harness_files(pref)
            if mp.is_file():
                cand = "harness:%s" % pref
                if cand not in _visited:
                    pid = _resolve_session_project_id(
                        cand,
                        thread_projects=thread_projects,
                        _visited=_visited,
                        _depth=_depth + 1,
                    )
                    if pid:
                        return pid
        except (OSError, ValueError):
            pass

    return ""


def _pick_fallback_alpha(sess, candidates, alpha_proj, alpha_root, s_proj, s_pack, s_root):
    if not candidates:
        return None
    if s_proj:
        same_proj = [w for w in candidates if alpha_proj.get(w["id"]) == s_proj]
        if same_proj:
            if s_pack and s_root:
                both = [w for w in same_proj if w.get("pack_id") == s_pack and alpha_root.get(w["id"]) == s_root]
                if both:
                    return both[0]["id"]
            if s_pack:
                by_pack = [w for w in same_proj if w.get("pack_id") == s_pack]
                if by_pack:
                    return by_pack[0]["id"]
            if s_root:
                by_root = [w for w in same_proj if alpha_root.get(w["id"]) == s_root]
                if by_root:
                    return by_root[0]["id"]
            return same_proj[0]["id"]
    if s_pack:
        same_pack = [w for w in candidates if w.get("pack_id") == s_pack]
        if sess.get("sender") == "user" and not s_proj:
            same_pack = [w for w in same_pack if s_root and alpha_root.get(w["id"]) == s_root]
        if same_pack:
            if s_proj:
                unassigned = [w for w in same_pack if alpha_proj.get(w["id"]) is None]
                pool = unassigned if unassigned else same_pack
            else:
                pool = same_pack
            if s_root:
                by_root = [w for w in pool if alpha_root.get(w["id"]) == s_root]
                if by_root:
                    return by_root[0]["id"]
            return pool[0]["id"]
    if s_root:
        same_root = [w for w in candidates if alpha_root.get(w["id"]) == s_root]
        if same_root:
            if s_proj:
                unassigned = [w for w in same_root if alpha_proj.get(w["id"]) is None]
                pool = unassigned if unassigned else same_root
            else:
                pool = same_root
            return pool[0]["id"]
    if sess.get("sender") != "user":
        if s_proj:
            unassigned = [w for w in candidates if alpha_proj.get(w["id"]) is None]
            if unassigned:
                return unassigned[0]["id"]
        return candidates[0]["id"]
    return None


_SESSIONS_CACHE_LOCK = threading.RLock()
_SESSIONS_SCAN_LOCK = threading.Lock()
_SESSIONS_CACHE_TTL_SECONDS = 3.0
_SESSIONS_CACHE_GENERATION = 0
_SESSIONS_CACHE = {"ts": 0.0, "key": None, "data": None}


def _invalidate_sessions_cache():
    """Drop the short-lived _list_sessions() TTL cache immediately after mutations."""
    global _SESSIONS_CACHE_GENERATION
    with _SESSIONS_CACHE_LOCK:
        _SESSIONS_CACHE_GENERATION += 1
        _SESSIONS_CACHE["ts"] = 0.0
        _SESSIONS_CACHE["key"] = None
        _SESSIONS_CACHE["data"] = None
        _invalidate_worktree_runs_cache()


def _safe_mtime_ns(path_obj):
    try:
        return os.stat(path_obj).st_mtime_ns
    except OSError:
        return 0


def _runs_meta_signature():
    """Fast zero-open fingerprint of *.meta.json files across runs dirs via os.scandir."""
    count = 0
    max_mtime = 0
    total_size = 0
    for rdir in _all_runs_dirs():
        try:
            with os.scandir(rdir) as it:
                for entry in it:
                    if not entry.name.endswith(".meta.json"):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    count += 1
                    if st.st_mtime_ns > max_mtime:
                        max_mtime = st.st_mtime_ns
                    total_size += st.st_size
        except OSError:
            continue
    return (count, max_mtime, total_size)


def _sessions_env_key():
    return (
        _SESSIONS_CACHE_GENERATION,
        _APPROVALS.version,
        str(RUNS_DIR),
        tuple(str(d) for d in EXTRA_RUNS_DIRS),
        str(WOLFEDEN_CONFIG_PATH),
        str(_projects.PROJECTS_PATH),
        id(_list_harness_sessions),
        id(_list_claude_sessions),
        id(_agy_store.list_antigravity_sessions),
        id(_pid_alive),
        _safe_mtime_ns(WOLFEDEN_CONFIG_PATH),
        _safe_mtime_ns(_projects.PROJECTS_PATH),
    )


def _sessions_cache_key():
    return (_sessions_env_key(), _runs_meta_signature())


def _list_sessions(use_cache=True):
    if not use_cache or _SESSIONS_CACHE_TTL_SECONDS <= 0:
        return _list_sessions_uncached()

    with _SESSIONS_CACHE_LOCK:
        key_now = _sessions_cache_key()
        cached = _SESSIONS_CACHE["data"]
        if (
            cached is not None
            and _SESSIONS_CACHE["key"] == key_now
            and (time.monotonic() - _SESSIONS_CACHE["ts"]) < _SESSIONS_CACHE_TTL_SECONDS
        ):
            return copy.deepcopy(cached)

    with _SESSIONS_SCAN_LOCK:
        with _SESSIONS_CACHE_LOCK:
            key_now = _sessions_cache_key()
            cached = _SESSIONS_CACHE["data"]
            if (
                cached is not None
                and _SESSIONS_CACHE["key"] == key_now
                and (time.monotonic() - _SESSIONS_CACHE["ts"]) < _SESSIONS_CACHE_TTL_SECONDS
            ):
                return copy.deepcopy(cached)
            gen_before = _SESSIONS_CACHE_GENERATION
            env_before = key_now[0]

        sessions = _list_sessions_uncached()

        with _SESSIONS_CACHE_LOCK:
            # The scan reflects the environment as it was under env_before, so
            # only drop it when generation or structural env state changed
            # mid-scan. Active runs ticking .meta.json mid-scan should still
            # populate the short TTL cache so concurrent polls coalesce.
            if _SESSIONS_CACHE_GENERATION == gen_before and _sessions_env_key() == env_before:
                _SESSIONS_CACHE["data"] = copy.deepcopy(sessions)
                _SESSIONS_CACHE["key"] = (env_before, _runs_meta_signature())
                _SESSIONS_CACHE["ts"] = time.monotonic()
        return sessions


def _list_sessions_uncached():
    harness_sessions = _list_harness_sessions()
    claude_sessions = _list_claude_sessions()
    agy_sessions = _agy_store.list_antigravity_sessions()

    def _register_sid(mapping, sid, entry, force=False):
        if not sid:
            return
        val = str(sid).strip()
        if not val:
            return
        if force or val not in mapping:
            mapping[val] = entry
        if val.startswith("local_") and len(val) > 6:
            stripped = val[6:]
            if force or stripped not in mapping:
                mapping[stripped] = entry

    harness_by_sid = {}
    for h in harness_sessions:
        for cand_sid in (h.get("session_id"), h.get("agy_conversation_id"), *(h.get("prior_session_ids") or ())):
            _register_sid(harness_by_sid, cand_sid, h)

    council_turn_sids = {
        c.get("session_id")
        for c in claude_sessions
        if not c.get("is_subagent") and c.get("session_id") and _is_ephemeral_council_prompt(c.get("label"))
    }

    kept_claude = []
    for c in claude_sessions:
        csid = c.get("session_id")
        if c.get("is_subagent"):
            if c.get("parent_session_id") in council_turn_sids:
                continue
            kept_claude.append(c)
            continue
        if csid and csid in council_turn_sids:
            continue
        owner = harness_by_sid.get(csid) if csid else None
        if owner is not None:
            owner.setdefault("alias_ids", [])
            if c["id"] not in owner["alias_ids"]:
                owner["alias_ids"].append(c["id"])
            if not owner.get("last_assistant_snippet") and c.get("last_assistant_snippet"):
                owner["last_assistant_snippet"] = c["last_assistant_snippet"]
            if not owner.get("actual_model") and c.get("model"):
                owner["actual_model"] = c["model"]
            continue
        kept_claude.append(c)

    agy_council_sids = {
        a.get("session_id")
        for a in agy_sessions
        if a.get("session_id")
        and (a.get("is_council_internal") or _is_ephemeral_council_prompt(a.get("label")))
    }

    kept_agy = []
    for a in agy_sessions:
        asid = a.get("session_id")
        if a.get("is_council_internal") or _is_ephemeral_council_prompt(a.get("label")):
            continue
        if a.get("is_subagent"):
            if a.get("parent_session_id") in agy_council_sids:
                continue
        elif asid and asid in agy_council_sids:
            continue
        owner = harness_by_sid.get(asid) if (not a.get("is_subagent") and asid) else None
        if owner is not None:
            owner.setdefault("alias_ids", [])
            if a["id"] not in owner["alias_ids"]:
                owner["alias_ids"].append(a["id"])
            if not owner.get("last_assistant_snippet") and a.get("last_assistant_snippet"):
                owner["last_assistant_snippet"] = a["last_assistant_snippet"]
            continue
        kept_agy.append(a)

    sessions = harness_sessions + kept_claude + kept_agy
    epoch = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    sessions.sort(key=lambda s: _parse_ts(s.get("updated_at")) or epoch, reverse=True)

    # Index primary (non-subagent) sessions by session_id (including prior/agy IDs) for parent nesting.
    by_sid = {}
    by_id = {}
    by_alias = {}
    for s in sessions:
        by_id[s["id"]] = s
        for aid in (s.get("alias_ids") or ()):
            if aid:
                aid_str = str(aid).strip()
                if aid_str and aid_str not in by_alias:
                    by_alias[aid_str] = s
        if not s.get("is_subagent"):
            prefer = s.get("source") == "harness"
            for cand_sid in (s.get("session_id"), s.get("agy_conversation_id"), *(s.get("prior_session_ids") or ())):
                _register_sid(by_sid, cand_sid, s, force=prefer)

    def _lookup_sid(val):
        if not val:
            return None
        key = str(val).strip()
        found = by_sid.get(key)
        if found is None and key.startswith("local_") and len(key) > 6:
            found = by_sid.get(key[6:])
        return found

    def _resolve_parent_target(val):
        if not val:
            return None
        key = str(val).strip()
        if not key:
            return None
        target = by_id.get(key) or by_alias.get(key) or _lookup_sid(key)
        if target is None and (key.startswith("claude:") or key.startswith("antigravity:")):
            target = _lookup_sid(key.split(":", 1)[1])
        return target

    profiles_state = _providers.load_profiles_state()
    thread_projects = (_projects.load_projects_state() or {}).get("thread_projects") or {}
    for s in sessions:
        if not s.get("provider_id"):
            s["provider_id"] = _provider_for_session(s)
        if not s.get("pack_id"):
            s["pack_id"] = _providers.session_pack_id(s, state=profiles_state)

    # Identify Alpha (Wolfe/Coyote/Neon/Rook) orchestrator anchors for scoped fallback nesting.
    alpha_sessions = [s for s in sessions if s.get("role") == "alpha" and s.get("source") != "antigravity"]
    alpha_proj = {w["id"]: _session_project_id(w, thread_projects) for w in alpha_sessions}
    alpha_root = {w["id"]: _repo_root(w.get("cwd")) for w in alpha_sessions}

    for s in sessions:
        parent_id = None
        raw_preset_pid = s.get("parent_id")
        preset_pid = raw_preset_pid.strip() if isinstance(raw_preset_pid, str) else ""
        psid = s.get("parent_session_id")
        if s.get("source") in ("antigravity", "harness") and preset_pid:
            target = _resolve_parent_target(preset_pid)
            if target is not None and target["id"] != s["id"]:
                parent_id = target["id"]
        if parent_id is None and psid:
            target = _resolve_parent_target(psid)
            if target is not None and target["id"] != s["id"]:
                parent_id = target["id"]
        used_fallback_parent = False
        if parent_id is None and s.get("source") == "harness" and s.get("role") != "alpha" and not s.get("parent_detached"):
            candidates = [w for w in alpha_sessions if w["id"] != s["id"]]
            if candidates:
                s_proj = _session_project_id(s, thread_projects)
                s_pack = s.get("pack_id")
                s_root = _repo_root(s.get("cwd"))
                parent_id = _pick_fallback_alpha(
                    s, candidates, alpha_proj, alpha_root, s_proj, s_pack, s_root
                )
                used_fallback_parent = bool(parent_id)
        s["parent_id"] = parent_id
        if used_fallback_parent:
            s["parent_is_fallback"] = True

    # Ensure no cycle or dangling link exists in parent_id before promoting parents to Beta.
    for s in sessions:
        path = [s["id"]]
        pos = {s["id"]: 0}
        cur = s.get("parent_id")
        while cur:
            if cur not in by_id:
                by_id[path[-1]]["parent_id"] = None
                break
            if cur in pos:
                for node_id in path[pos[cur]:]:
                    by_id[node_id]["parent_id"] = None
                break
            pos[cur] = len(path)
            path.append(cur)
            cur = by_id[cur].get("parent_id")

    # Promote any parent that has child sessions from Pup to Beta (unless already Alpha).
    parent_ids_with_kids = {s["parent_id"] for s in sessions if s.get("parent_id")}
    for pid in parent_ids_with_kids:
        p = by_id.get(pid)
        if p and p.get("role") == "pup":
            p["role"] = "beta"

    for s in sessions:
        _attach_git_pr(s)

    sg = _compute_spend_guard(harness_sessions=harness_sessions, agy_sessions=agy_sessions)
    _differentiate_alphas(sessions)
    cfg = _read_wolfeden_config()
    custom_titles = _clean_custom_titles(cfg.get("custom_titles"))
    status_previews = _clean_status_previews(cfg.get("status_previews"))
    has_api_credits_env = bool(os.environ.get("ANTHROPIC_API_KEY"))
    name_map = {}
    alias_map = {}
    for s in sessions:
        s["auto_title"] = s.get("display_title") or ""
        override = custom_titles.get(s.get("id"))
        if not override:
            for aid in (s.get("alias_ids") or ()):
                override = custom_titles.get(aid)
                if override:
                    break
        if override:
            s["display_title"] = override
            s["is_renamed"] = True
        preview_entry = _resolve_preview_for_session(s, status_previews)
        if preview_entry:
            s["status_preview"] = preview_entry["text"]
            s["status_preview_kind"] = preview_entry["kind"]
            s["status_preview_updated_at"] = preview_entry["updated_at"]
            s["status_preview_is_fallback"] = False
        elif s.get("blocker_summary"):
            s["status_preview"] = s["blocker_summary"]
            s["status_preview_kind"] = "blocked"
            s["status_preview_updated_at"] = s.get("updated_at")
            s["status_preview_is_fallback"] = True
        elif s.get("last_assistant_snippet"):
            s["status_preview"] = s["last_assistant_snippet"]
            s["status_preview_kind"] = "snippet"
            s["status_preview_updated_at"] = s.get("updated_at")
            s["status_preview_is_fallback"] = True
        else:
            s["status_preview"] = ""
            s["status_preview_kind"] = ""
            s["status_preview_updated_at"] = None
            s["status_preview_is_fallback"] = False
        try:
            _observe_blocked_status_transition(s, async_dispatch=True)
        except Exception:
            pass
        if s.get("id"):
            canon_id = str(s["id"])
            for aid in (s.get("alias_ids") or ()):
                if isinstance(aid, str) and aid.strip():
                    alias_map[aid.strip()] = canon_id
            sess_sid = s.get("session_id")
            if isinstance(sess_sid, str) and sess_sid.strip():
                c_alias = "claude:%s" % sess_sid.strip()
                if c_alias != canon_id:
                    alias_map[c_alias] = canon_id
            agy_cid = s.get("agy_conversation_id")
            if isinstance(agy_cid, str) and agy_cid.strip():
                a_alias = "antigravity:%s" % agy_cid.strip()
                if a_alias != canon_id:
                    alias_map[a_alias] = canon_id
            for prior_sid in (s.get("prior_session_ids") or ()):
                if isinstance(prior_sid, str) and prior_sid.strip():
                    ps = prior_sid.strip()
                    for p_alias in ("antigravity:%s" % ps, "claude:%s" % ps):
                        if p_alias != canon_id:
                            alias_map[p_alias] = canon_id
        s["uses_claude_credits"] = bool(
            s.get("has_fallback_credit")
            or (
                s.get("uses_claude_model")
                and (s.get("status") == "running" or has_api_credits_env or sg.get("limit_reached") or sg.get("effective_low_spend"))
            )
        )
        if not s.get("billing_source"):
            b_src, b_lbl = _session_billing_info(s)
            s["billing_source"] = b_src
            s["billing_label"] = b_lbl
        if "model_mismatch" not in s:
            s["model_mismatch"] = False
            s["mismatch_detail"] = ""
        if "fallback_notice" not in s:
            s["fallback_notice"] = ""
        _attach_plan_quota_stats(s, sg=sg, cfg=cfg)
        sid_for_approvals = str(s.get("id") or "").strip()
        pending_list = _APPROVALS.list_for_session(sid_for_approvals) if sid_for_approvals else []
        s["pending_approvals"] = pending_list
        s["pending_approval_count"] = len(pending_list)
        disp = s.get("display_title") or s.get("label") or ""
        if disp:
            if s.get("id"):
                name_map[str(s["id"])] = disp
            if not s.get("is_subagent"):
                for k_id in (
                    s.get("session_id"),
                    s.get("agy_conversation_id"),
                    *(s.get("prior_session_ids") or ()),
                    *(s.get("alias_ids") or ()),
                ):
                    if k_id:
                        name_map[str(k_id)] = disp
    global _SESSION_NAME_MAP
    _SESSION_NAME_MAP = name_map
    with _ALIAS_MAP_LOCK:
        _ALIAS_TO_CANONICAL.clear()
        _ALIAS_TO_CANONICAL.update(alias_map)

    return sessions


CLAUDE_API_RATES = {
    "opus": (4.0, 0.20, 5.0, 20.0),
    "sonnet": (2.0, 0.10, 2.50, 10.0),
}

ECOSYSTEM_API_RATES = {
    "claude": {
        "high": (4.0, 0.20, 5.0, 20.0),
        "mid": (2.0, 0.10, 2.50, 10.0),
        "top": (4.0, 0.20, 5.0, 20.0),
        "high_label": "Opus 5.5",
        "mid_label": "Sonnet 5.5",
        "top_label": "Opus 5.5",
    },
    "codex": {
        "high": (2.0, 0.10, 2.0, 10.0),
        "mid": (1.0, 0.05, 1.0, 5.0),
        "top": (8.0, 0.40, 8.0, 40.0),
        "high_label": "GPT-6.2 Sol",
        "mid_label": "GPT-6.1 Terra",
        "top_label": "GPT-6.2 Astra",
    },
    "gemini": {
        "high": (3.0, 0.15, 3.0, 15.0),
        "mid": (2.0, 0.10, 2.0, 10.0),
        "top": (3.0, 0.15, 3.0, 15.0),
        "high_label": "Gemini 4 Neon",
        "mid_label": "Gemini 4 Argon",
        "top_label": "Gemini 4 Neon",
    },
}


def _cost_from_rates(inp, cr, cw, out, rates):
    in_r, cr_r, cw_r, out_r = rates
    return (inp * in_r + cr * cr_r + cw * cw_r + out * out_r) / 1_000_000.0


def _claude_baseline_for(model_label):
    """Map an offloaded packrun or local model to the Claude Cloud API tier it replaces."""
    low = (model_label or "").lower()
    if "glm-5.4" in low or "glm-pro" in low:
        return "opus"
    return "sonnet"


def _find_ccr_usage_db():
    """Return Claude Code Router's usage.sqlite path if present on this machine."""
    candidates = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(pathlib.Path(appdata) / "claude-code-router" / "usage.sqlite")
    home = pathlib.Path.home()
    candidates.extend([
        home / "Library" / "Application Support" / "claude-code-router" / "usage.sqlite",
        home / ".config" / "claude-code-router" / "usage.sqlite",
        home / ".claude-code-router" / "usage.sqlite",
    ])
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def _query_ccr_usage(cutoff_iso=None):
    """Read aggregated request/token/cost rows from CCR usage.sqlite (read-only), or None."""
    db_path = _find_ccr_usage_db()
    if db_path is None:
        return None
    con = None
    try:
        con = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2.0)
        sql = (
            "SELECT provider, model, COUNT(*), "
            "SUM(COALESCE(input_tokens, 0)), "
            "SUM(COALESCE(cache_read_tokens, 0)), "
            "SUM(COALESCE(cache_write_tokens, 0)), "
            "SUM(COALESCE(output_tokens, 0)), "
            "SUM(COALESCE(cost_usd, 0.0)), "
            "MIN(created_at), MAX(created_at) "
            "FROM usage_events "
        )
        params = ()
        if cutoff_iso:
            sql += "WHERE created_at >= ? "
            params = (cutoff_iso,)
        sql += "GROUP BY provider, model"
        return con.execute(sql, params).fetchall()
    except (sqlite3.Error, OSError):
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def _query_ccr_daily_usage(cutoff_iso=None):
    """Read per-day provider/model rows from CCR usage.sqlite (read-only), or None."""
    db_path = _find_ccr_usage_db()
    if db_path is None:
        return None
    con = None
    try:
        con = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=2.0)
        sql = (
            "SELECT substr(created_at, 1, 10) AS day, provider, model, COUNT(*), "
            "SUM(COALESCE(input_tokens, 0)), "
            "SUM(COALESCE(cache_read_tokens, 0)), "
            "SUM(COALESCE(cache_write_tokens, 0)), "
            "SUM(COALESCE(output_tokens, 0)), "
            "SUM(COALESCE(cost_usd, 0.0)) "
            "FROM usage_events "
        )
        params = ()
        if cutoff_iso:
            sql += "WHERE created_at >= ? "
            params = (cutoff_iso,)
        sql += "GROUP BY day, provider, model ORDER BY day ASC"
        return con.execute(sql, params).fetchall()
    except (sqlite3.Error, OSError):
        return None
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass


def _is_direct_anthropic_ccr_row(provider, model, is_local):
    """Return True when a CCR usage row represents paid non-subscription Anthropic API usage."""
    if is_local:
        return False
    model_label = _short_model_label(model, model)
    if _model_family(model_label) != "claude":
        return False
    prov = str(provider or "").strip().lower()
    if any(tok in prov for tok in ("sub", "oauth", "claude-max", "claude-pro")):
        return False
    return True


def _read_overage_entries_unlocked():
    if not WOLFEDEN_OVERAGE_PATH.is_file():
        return []
    try:
        data = json.loads(WOLFEDEN_OVERAGE_PATH.read_text(encoding="utf-8"))
        entries = data.get("entries") if isinstance(data, dict) else data
        return [e for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    except (OSError, ValueError):
        return []


def _write_overage_entries_unlocked(entries):
    WOLFEDEN_OVERAGE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = WOLFEDEN_OVERAGE_PATH.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"entries": entries}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    tmp.replace(WOLFEDEN_OVERAGE_PATH)


def _add_overage_entry(payload):
    if not isinstance(payload, dict):
        raise ValueError("JSON object expected")
    try:
        amount = round(float(payload.get("amount_usd") or 0.0), 4)
    except (TypeError, ValueError):
        raise ValueError("amount_usd must be a number")
    if amount <= 0:
        raise ValueError("amount_usd must be positive")
    raw_date = str(payload.get("date") or "").strip()
    if raw_date:
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", raw_date):
            raise ValueError("date must be YYYY-MM-DD")
        date_str = raw_date
    else:
        date_str = _utcnow().strftime("%Y-%m-%d")
    note = str(payload.get("note") or "").strip()[:160]
    entry = {
        "id": "ov_" + uuid.uuid4().hex[:10],
        "date": date_str,
        "amount_usd": round(amount, 2) if round(amount, 2) == amount else amount,
        "note": note,
        "created_at": _iso(_utcnow()),
    }
    with _OVERAGE_LOCK:
        entries = _read_overage_entries_unlocked()
        entries.append(entry)
        entries.sort(key=lambda e: (str(e.get("date") or ""), str(e.get("created_at") or "")), reverse=True)
        _write_overage_entries_unlocked(entries)
    return entry


def _delete_overage_entry(entry_id):
    eid = str(entry_id or "").strip()
    with _OVERAGE_LOCK:
        entries = _read_overage_entries_unlocked()
        remaining = [e for e in entries if e.get("id") != eid]
        if len(remaining) == len(entries):
            raise LookupError("overage entry not found")
        _write_overage_entries_unlocked(remaining)
    return True


def _observed_hours_for(first_ts_epoch, now_epoch, win_hours):
    """Clamp observed active span to [24h, win_hours] so bursts don't explode and empty days don't dilute."""
    if first_ts_epoch is None:
        return win_hours if win_hours is not None else 168.0
    span_h = max(24.0, (now_epoch - first_ts_epoch) / 3600.0)
    if win_hours is not None:
        return min(win_hours, span_h)
    return span_h


def _model_family(model_label):
    ml = str(model_label or "").lower()
    if "gemini" in ml or "antigravity" in ml or any(w in ml for w in ("neon", "carbon", "argon", "hydrogen")):
        return "antigravity"
    if "codex" in ml or "gpt-" in ml or any(w in ml for w in ("astra", "sol", "terra", "luna")):
        return "codex"
    if "deepseek" in ml:
        return "deepseek"
    if "glm" in ml:
        return "glm"
    if "qwen" in ml or "vllm" in ml or "basalt" in ml:
        return "qwen"
    if "claude" in ml or "opus" in ml or "sonnet" in ml or "haiku" in ml or "fable" in ml:
        return "claude"
    return "unknown"


def _compute_usage_report(window="7d", harness_sessions=None):
    """Aggregate cost, tokens, cache hits, actual API overage, daily trends, and active threads."""
    now = _utcnow()
    now_epoch = now.timestamp()
    hours_map = {"24h": 24.0, "7d": 168.0, "30d": 720.0, "all": None}
    trend_days_map = {"24h": 1, "7d": 7, "30d": 30, "all": 30}
    if window not in hours_map:
        window = "7d"
    win_hours = hours_map[window]
    trend_days = trend_days_map[window]
    cutoff = now - datetime.timedelta(hours=win_hours) if win_hours is not None else None
    cutoff_epoch = cutoff.timestamp() if cutoff is not None else None

    today_date = now.date()
    day_keys = [
        (today_date - datetime.timedelta(days=i)).strftime("%Y-%m-%d")
        for i in range(trend_days - 1, -1, -1)
    ]
    daily_map = {
        d: {
            "packrun_cost_usd": 0.0,
            "tier_equiv_usd": 0.0,
            "claude_sub_equiv_usd": 0.0,
            "fallback_credit_usd": 0.0,
            "direct_api_usd": 0.0,
            "manual_overage_usd": 0.0,
            "overage_events": 0,
        }
        for d in day_keys
    }
    daily_cutoff_dt = now - datetime.timedelta(days=trend_days)
    daily_cutoff_iso = _iso(daily_cutoff_dt) if window == "all" else (_iso(cutoff) if cutoff is not None else None)

    by_model_map = {}

    def ensure_bucket(model_label, provider, is_local, is_sub):
        bucket = by_model_map.get(model_label)
        if bucket is None:
            bucket = {
                "model": model_label,
                "family": _model_family(model_label),
                "provider": provider or "Other",
                "is_local": bool(is_local),
                "is_subscription": bool(is_sub),
                "active_threads": 0,
                "total_threads": 0,
                "requests": 0,
                "input_tokens": 0,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "est_cost_usd": 0.0,
                "any_sampled": False,
                "first_ts_epoch": None,
            }
            by_model_map[model_label] = bucket
        return bucket

    def touch_ts(bucket, ts_epoch):
        if ts_epoch is not None and (bucket["first_ts_epoch"] is None or ts_epoch < bucket["first_ts_epoch"]):
            bucket["first_ts_epoch"] = ts_epoch

    tot_cost = 0.0
    packrun_cost = 0.0
    claude_equiv_cost = 0.0
    tot_inp = 0
    tot_cr = 0
    tot_cw = 0
    tot_out = 0
    packrun_tokens = 0
    active_threads = 0
    total_threads = 0
    packrun_first_ts = None
    claude_first_ts = None
    fallback_credit_usd = 0.0
    fallback_credit_events = 0
    direct_api_usd = 0.0
    direct_api_events = 0

    # 1) Harness / packrun thread counts + optional CCR ground-truth OpenRouter/local totals
    harness_sessions = list(harness_sessions) if harness_sessions is not None else _list_harness_sessions()
    harness_filtered = []
    harness_threads_by_model = {}
    for s in harness_sessions:
        ts = _parse_ts(s.get("updated_at")) or _parse_ts(s.get("started_at"))
        if cutoff is not None and (ts is None or ts < cutoff):
            continue
        harness_filtered.append((s, ts))
        total_threads += 1
        is_running = s.get("status") == "running"
        if is_running:
            active_threads += 1
        mlabel = _short_model_label(s.get("model"), s.get("resolved_model"))
        counts = harness_threads_by_model.setdefault(mlabel, [0, 0])
        counts[0] += 1
        if is_running:
            counts[1] += 1

    ccr_rows = _query_ccr_usage(_iso(cutoff) if cutoff is not None else None)
    if ccr_rows is not None:
        cost_source = "ccr"
        matched_harness_labels = set()
        for provider, model, req_count, inp, cr, cw, out, cost_usd, min_ts_str, _max_ts_str in ccr_rows:
            model_label = _short_model_label(model, model)
            _, default_provider, is_local, is_sub = _rate_for_model(model, model)
            inp = int(inp or 0)
            cr = int(cr or 0)
            cw = int(cw or 0)
            out = int(out or 0)
            ttok = inp + cr + cw + out
            if is_local:
                cost = 0.0
            elif cost_usd is not None and float(cost_usd) > 0:
                cost = float(cost_usd)
            else:
                cost = _compute_usage_stats(model, model, {
                    "input_tokens": inp,
                    "cache_read_input_tokens": cr,
                    "cache_creation_input_tokens": cw,
                    "output_tokens": out,
                })["est_cost_usd"]
            first_dt = _parse_ts(min_ts_str)
            first_epoch = first_dt.timestamp() if first_dt is not None else None
            if first_epoch is not None and (packrun_first_ts is None or first_epoch < packrun_first_ts):
                packrun_first_ts = first_epoch

            bucket = ensure_bucket(model_label, provider or default_provider, is_local, is_sub)
            t_tot, t_act = harness_threads_by_model.get(model_label, [0, 0])
            matched_harness_labels.add(model_label)
            bucket["total_threads"] += t_tot
            bucket["active_threads"] += t_act
            bucket["requests"] += int(req_count or 0)
            bucket["input_tokens"] += inp
            bucket["cache_read_tokens"] += cr
            bucket["cache_write_tokens"] += cw
            bucket["output_tokens"] += out
            bucket["total_tokens"] += ttok
            bucket["est_cost_usd"] += cost
            touch_ts(bucket, first_epoch)

            tot_cost += cost
            packrun_cost += cost
            packrun_tokens += ttok
            tot_inp += inp
            tot_cr += cr
            tot_cw += cw
            tot_out += out
            if _is_direct_anthropic_ccr_row(provider, model, is_local) and cost > 0:
                direct_api_usd += cost
                direct_api_events += int(req_count or 1)

        for mlabel, (t_tot, t_act) in harness_threads_by_model.items():
            if mlabel not in matched_harness_labels:
                _, prov, is_loc, is_sub = _rate_for_model(mlabel, mlabel)
                bucket = ensure_bucket(mlabel, prov, is_loc, is_sub)
                bucket["total_threads"] += t_tot
                bucket["active_threads"] += t_act

        ccr_daily = _query_ccr_daily_usage(daily_cutoff_iso) or []
        for day, provider, model, req_count, d_inp, d_cr, d_cw, d_out, d_cost in ccr_daily:
            if day not in daily_map:
                continue
            model_label = _short_model_label(model, model)
            _, _def_prov, is_local, _is_sub = _rate_for_model(model, model)
            d_inp = int(d_inp or 0)
            d_cr = int(d_cr or 0)
            d_cw = int(d_cw or 0)
            d_out = int(d_out or 0)
            if is_local:
                row_cost = 0.0
            elif d_cost is not None and float(d_cost) > 0:
                row_cost = float(d_cost)
            else:
                row_cost = _compute_usage_stats(model, model, {
                    "input_tokens": d_inp,
                    "cache_read_input_tokens": d_cr,
                    "cache_creation_input_tokens": d_cw,
                    "output_tokens": d_out,
                })["est_cost_usd"]
            slot = daily_map[day]
            if _is_direct_anthropic_ccr_row(provider, model, is_local) and row_cost > 0:
                slot["direct_api_usd"] += row_cost
                slot["overage_events"] += int(req_count or 1)
            else:
                slot["packrun_cost_usd"] += row_cost
                tier = _claude_baseline_for(model_label)
                slot["tier_equiv_usd"] += _cost_from_rates(d_inp, d_cr, d_cw, d_out, CLAUDE_API_RATES[tier])
    else:
        cost_source = "packrun"
        for s, ts in harness_filtered:
            st = s.get("stats") or {}
            model_label = _short_model_label(s.get("model"), s.get("resolved_model"))
            inp = int(st.get("input_tokens") or 0)
            cr = int(st.get("cache_read_tokens") or 0)
            cw = int(st.get("cache_write_tokens") or 0)
            out = int(st.get("output_tokens") or 0)
            ttok = int(st.get("total_tokens") or 0)
            cost = float(st.get("est_cost_usd") or 0.0)
            start_dt = _parse_ts(s.get("started_at")) or ts
            first_epoch = start_dt.timestamp() if start_dt is not None else None
            if first_epoch is not None and (packrun_first_ts is None or first_epoch < packrun_first_ts):
                packrun_first_ts = first_epoch

            bucket = ensure_bucket(model_label, st.get("provider"), st.get("is_local"), st.get("is_subscription"))
            bucket["total_threads"] += 1
            if s.get("status") == "running":
                bucket["active_threads"] += 1
            bucket["input_tokens"] += inp
            bucket["cache_read_tokens"] += cr
            bucket["cache_write_tokens"] += cw
            bucket["output_tokens"] += out
            bucket["total_tokens"] += ttok
            bucket["est_cost_usd"] += cost
            touch_ts(bucket, first_epoch)

            tot_cost += cost
            packrun_cost += cost
            packrun_tokens += ttok
            tot_inp += inp
            tot_cr += cr
            tot_cw += cw
            tot_out += out
            if first_epoch is not None:
                day = datetime.datetime.fromtimestamp(first_epoch, datetime.timezone.utc).strftime("%Y-%m-%d")
                if day in daily_map:
                    slot = daily_map[day]
                    slot["packrun_cost_usd"] += cost
                    if not st.get("is_subscription"):
                        tier = _claude_baseline_for(model_label)
                        slot["tier_equiv_usd"] += _cost_from_rates(inp, cr, cw, out, CLAUDE_API_RATES[tier])

    # 2) Native Claude subscription transcripts (message-timestamp filtered within window)
    if _has_claude_projects_root():
        candidates = [
            (mtime, pathlib.Path(path))
            for mtime, path, _size in _walk_transcripts()
            if cutoff_epoch is None or mtime >= cutoff_epoch
        ]
        candidates.sort(key=lambda item: item[0], reverse=True)
        for mtime, path in candidates[:MAX_USAGE_CLAUDE_SESSIONS]:
            entry, usage_events = _scan_claude_file_with_events(path)
            if not entry:
                continue
            acc, first_ev_ts = _sum_usage_records(usage_events, cutoff_epoch)
            ts = _parse_ts(entry.get("updated_at")) or _parse_ts(entry.get("started_at"))
            ts_epoch = ts.timestamp() if ts is not None else mtime
            if cutoff_epoch is not None and ts_epoch < cutoff_epoch and sum(acc.values()) == 0:
                continue

            model = entry.get("model")
            model_label = _short_model_label(model, entry.get("resolved_model"))
            sampled = bool((entry.get("stats") or {}).get("cost_is_sampled"))
            st = _compute_usage_stats(model, model, acc, sampled=sampled)

            is_running = entry.get("status") == "running"
            total_threads += 1
            if is_running:
                active_threads += 1

            first_epoch = first_ev_ts if first_ev_ts is not None else ts_epoch
            if first_epoch is not None and (claude_first_ts is None or first_epoch < claude_first_ts):
                claude_first_ts = first_epoch

            inp = st["input_tokens"]
            cr = st["cache_read_tokens"]
            cw = st["cache_write_tokens"]
            out = st["output_tokens"]
            ttok = st["total_tokens"]
            cost = st["est_cost_usd"]

            bucket = ensure_bucket(model_label, st["provider"], st["is_local"], st["is_subscription"])
            bucket["total_threads"] += 1
            if is_running:
                bucket["active_threads"] += 1
            bucket["input_tokens"] += inp
            bucket["cache_read_tokens"] += cr
            bucket["cache_write_tokens"] += cw
            bucket["output_tokens"] += out
            bucket["total_tokens"] += ttok
            bucket["est_cost_usd"] += cost
            if sampled:
                bucket["any_sampled"] = True
            touch_ts(bucket, first_epoch)

            tot_cost += cost
            claude_equiv_cost += cost
            tot_inp += inp
            tot_cr += cr
            tot_cw += cw
            tot_out += out

            by_day_usage = _group_usage_by_day(usage_events, cutoff_epoch)
            for d_str, d_acc in by_day_usage.items():
                if d_str in daily_map:
                    d_st = _compute_usage_stats(model, model, d_acc, sampled=sampled)
                    daily_map[d_str]["claude_sub_equiv_usd"] += d_st["est_cost_usd"]

            ov_acc, ov_cnt, ov_days = _sum_overage_records(usage_events, cutoff_epoch)
            if ov_cnt > 0:
                ov_st = _compute_usage_stats(model, model, ov_acc, sampled=sampled)
                fallback_credit_usd += ov_st["est_cost_usd"]
                fallback_credit_events += ov_cnt
                for d_str, (d_inp, d_cw, d_cr, d_out, d_cnt) in ov_days.items():
                    if d_str in daily_map:
                        d_ov_st = _compute_usage_stats(model, model, {
                            "input_tokens": d_inp,
                            "cache_creation_input_tokens": d_cw,
                            "cache_read_input_tokens": d_cr,
                            "output_tokens": d_out,
                        }, sampled=sampled)
                        daily_map[d_str]["fallback_credit_usd"] += d_ov_st["est_cost_usd"]
                        daily_map[d_str]["overage_events"] += d_cnt

    by_model = []
    tier_equiv_offload = 0.0
    opus_equiv_offload = 0.0
    tier_equiv_weekly = 0.0
    opus_equiv_weekly = 0.0
    eco_acc = {
        eco: {"tier_offload": 0.0, "top_offload": 0.0, "tier_weekly": 0.0, "top_weekly": 0.0}
        for eco in ECOSYSTEM_API_RATES
    }
    for b in by_model_map.values():
        b_in = b["input_tokens"] + b["cache_read_tokens"] + b["cache_write_tokens"]
        b["cache_hit_pct"] = round((b["cache_read_tokens"] / b_in) * 100.0, 1) if b_in > 0 else 0.0
        obs_h = _observed_hours_for(b.pop("first_ts_epoch", None), now_epoch, win_hours)
        b["observed_days"] = round(obs_h / 24.0, 1)
        b["est_cost_usd"] = round(b["est_cost_usd"], 4)
        b["projected_weekly_usd"] = round(b["est_cost_usd"] * (168.0 / obs_h), 2)
        if not b.get("is_subscription"):
            tier = _claude_baseline_for(b.get("model"))
            b_inp = b["input_tokens"]
            b_cr = b["cache_read_tokens"]
            b_cw = b["cache_write_tokens"]
            b_out = b["output_tokens"]
            t_eq = _cost_from_rates(b_inp, b_cr, b_cw, b_out, CLAUDE_API_RATES[tier])
            o_eq = _cost_from_rates(b_inp, b_cr, b_cw, b_out, CLAUDE_API_RATES["opus"])
            saved = max(0.0, t_eq - b["est_cost_usd"]) if t_eq > 0 else 0.0
            b["claude_baseline"] = "Opus 5.5" if tier == "opus" else "Sonnet 5.5"
            b["claude_equiv_usd"] = round(t_eq, 4)
            b["saved_usd"] = round(saved, 4)
            b["savings_pct"] = round((saved / t_eq) * 100.0, 1) if t_eq > 0 else 0.0
            tier_equiv_offload += t_eq
            opus_equiv_offload += o_eq
            scale = 168.0 / obs_h
            tier_equiv_weekly += t_eq * scale
            opus_equiv_weekly += o_eq * scale

            eco_map = {}
            is_high = tier == "opus"
            for eco, cfg_rates in ECOSYSTEM_API_RATES.items():
                e_tier_eq = _cost_from_rates(b_inp, b_cr, b_cw, b_out, cfg_rates["high" if is_high else "mid"])
                e_top_eq = _cost_from_rates(b_inp, b_cr, b_cw, b_out, cfg_rates["top"])
                e_saved = max(0.0, e_tier_eq - b["est_cost_usd"]) if e_tier_eq > 0 else 0.0
                eco_map[eco] = {
                    "baseline": cfg_rates["high_label"] if is_high else cfg_rates["mid_label"],
                    "tier_equiv_usd": round(e_tier_eq, 4),
                    "top_equiv_usd": round(e_top_eq, 4),
                    "saved_usd": round(e_saved, 4),
                    "savings_pct": round((e_saved / e_tier_eq) * 100.0, 1) if e_tier_eq > 0 else 0.0,
                }
                eco_acc[eco]["tier_offload"] += e_tier_eq
                eco_acc[eco]["top_offload"] += e_top_eq
                eco_acc[eco]["tier_weekly"] += e_tier_eq * scale
                eco_acc[eco]["top_weekly"] += e_top_eq * scale
            b["ecosystem_savings"] = eco_map
        by_model.append(b)
    by_model.sort(key=lambda r: (r["active_threads"], r["total_tokens"]), reverse=True)

    packrun_obs_h = _observed_hours_for(packrun_first_ts, now_epoch, win_hours)
    valid_starts = [t for t in (packrun_first_ts, claude_first_ts) if t is not None]
    all_obs_h = _observed_hours_for(min(valid_starts) if valid_starts else None, now_epoch, win_hours)
    projected_weekly_packrun = round(packrun_cost * (168.0 / packrun_obs_h), 2)
    projected_weekly_all = round(sum(b["projected_weekly_usd"] for b in by_model), 2)

    saved_vs_tier = max(0.0, tier_equiv_offload - packrun_cost) if tier_equiv_offload > 0 else 0.0
    saved_vs_opus = max(0.0, opus_equiv_offload - packrun_cost) if opus_equiv_offload > 0 else 0.0
    total_claude_work_equiv = claude_equiv_cost + tier_equiv_offload
    ultra_offload_pct = (
        round((tier_equiv_offload / total_claude_work_equiv) * 100.0, 1)
        if total_claude_work_equiv > 0
        else 0.0
    )

    savings_by_ecosystem = {}
    for eco, acc in eco_acc.items():
        cfg_rates = ECOSYSTEM_API_RATES[eco]
        e_t_off = acc["tier_offload"]
        e_top_off = acc["top_offload"]
        e_saved_tier = max(0.0, e_t_off - packrun_cost) if e_t_off > 0 else 0.0
        e_saved_top = max(0.0, e_top_off - packrun_cost) if e_top_off > 0 else 0.0
        e_work_eq = claude_equiv_cost + e_t_off
        savings_by_ecosystem[eco] = {
            "packrun_actual_usd": round(packrun_cost, 4),
            "tier_equiv_usd": round(e_t_off, 4),
            "top_equiv_usd": round(e_top_off, 4),
            "saved_vs_tier_usd": round(e_saved_tier, 4),
            "saved_vs_top_usd": round(e_saved_top, 4),
            "pct_vs_tier": round((e_saved_tier / e_t_off) * 100.0, 1) if e_t_off > 0 else 0.0,
            "pct_vs_top": round((e_saved_top / e_top_off) * 100.0, 1) if e_top_off > 0 else 0.0,
            "weekly_actual_usd": projected_weekly_packrun,
            "weekly_saved_tier_usd": round(max(0.0, acc["tier_weekly"] - projected_weekly_packrun), 2),
            "weekly_saved_top_usd": round(max(0.0, acc["top_weekly"] - projected_weekly_packrun), 2),
            "tier_bar_label": f"Tier-matched API ({cfg_rates['high_label']} / {cfg_rates['mid_label']})",
            "top_bar_label": f"All-{cfg_rates['top_label']} Cloud API baseline",
            "top_label": cfg_rates["top_label"],
            "quota_offload_pct": round((e_t_off / e_work_eq) * 100.0, 1) if e_work_eq > 0 else 0.0,
        }

    with _OVERAGE_LOCK:
        all_manual_entries = _read_overage_entries_unlocked()
    win_start_day = day_keys[0]
    manual_in_window = [
        e for e in all_manual_entries
        if (window == "all" or str(e.get("date") or "") >= win_start_day)
    ]
    manual_overage_usd = 0.0
    extra_old_overage_dates = set()
    for me in manual_in_window:
        amt = float(me.get("amount_usd") or 0.0)
        d_str = str(me.get("date") or "")
        manual_overage_usd += amt
        if d_str in daily_map:
            daily_map[d_str]["manual_overage_usd"] += amt
            daily_map[d_str]["overage_events"] += 1
        elif window == "all" and d_str and amt > 0:
            extra_old_overage_dates.add(d_str)

    daily_trend = []
    overage_day_count = len(extra_old_overage_dates)
    for d_str in day_keys:
        slot = daily_map[d_str]
        saved_day = max(0.0, slot["tier_equiv_usd"] - slot["packrun_cost_usd"])
        ov_day = slot["fallback_credit_usd"] + slot["direct_api_usd"] + slot["manual_overage_usd"]
        if ov_day > 0:
            overage_day_count += 1
        daily_trend.append({
            "date": d_str,
            "packrun_cost_usd": round(slot["packrun_cost_usd"], 4),
            "saved_vs_claude_usd": round(saved_day, 4),
            "claude_sub_equiv_usd": round(slot["claude_sub_equiv_usd"], 4),
            "claude_api_overage_usd": round(ov_day, 4),
            "fallback_credit_usd": round(slot["fallback_credit_usd"], 4),
            "direct_api_usd": round(slot["direct_api_usd"], 4),
            "manual_overage_usd": round(slot["manual_overage_usd"], 4),
            "overage_events": int(slot["overage_events"]),
        })

    streak_days = 0
    for item in reversed(daily_trend):
        if item["claude_api_overage_usd"] > 0:
            break
        streak_days += 1

    total_overage_usd = round(fallback_credit_usd + direct_api_usd + manual_overage_usd, 4)
    total_overage_events = int(fallback_credit_events + direct_api_events + len(manual_in_window))
    avg_overage_magnitude = round(total_overage_usd / overage_day_count, 2) if overage_day_count > 0 else 0.0
    net_savings_usd = round(saved_vs_tier - total_overage_usd, 2)
    overage_summary = {
        "total_overage_usd": total_overage_usd,
        "fallback_credit_usd": round(fallback_credit_usd, 4),
        "direct_api_usd": round(direct_api_usd, 4),
        "manual_overage_usd": round(manual_overage_usd, 4),
        "overage_events": total_overage_events,
        "overage_days": overage_day_count,
        "tracked_days": len(daily_trend),
        "avg_overage_magnitude_usd": avg_overage_magnitude,
        "zero_overage_streak_days": streak_days,
        "net_savings_usd": net_savings_usd,
        "status": "clean" if total_overage_usd <= 0 else "overage",
        "manual_entries": manual_in_window[:30],
    }

    all_in = tot_inp + tot_cr + tot_cw
    all_tokens = all_in + tot_out
    try:
        provider_quotas_out = _fetch_all_provider_quotas()
    except Exception:
        provider_quotas_out = {}
    return {
        "window": window,
        "summary": {
            "total_cost_usd": round(tot_cost, 4),
            "packrun_cost_usd": round(packrun_cost, 4),
            "claude_api_equiv_usd": round(claude_equiv_cost, 4),
            "projected_weekly_usd": projected_weekly_all,
            "projected_weekly_packrun_usd": projected_weekly_packrun,
            "packrun_observed_days": round(packrun_obs_h / 24.0, 1),
            "observed_days": round(all_obs_h / 24.0, 1),
            "cost_source": cost_source,
            "total_tokens": all_tokens,
            "cache_read_tokens": tot_cr,
            "cache_hit_pct": round((tot_cr / all_in) * 100.0, 1) if all_in > 0 else 0.0,
            "active_threads": active_threads,
            "total_threads": total_threads,
            "offload_pct": round((packrun_tokens / all_tokens) * 100.0, 1) if all_tokens > 0 else 0.0,
            "overage": overage_summary,
            "savings": {
                "packrun_actual_usd": round(packrun_cost, 4),
                "claude_tier_equiv_usd": round(tier_equiv_offload, 4),
                "claude_opus_equiv_usd": round(opus_equiv_offload, 4),
                "saved_vs_tier_usd": round(saved_vs_tier, 4),
                "saved_vs_opus_usd": round(saved_vs_opus, 4),
                "pct_vs_tier": round((saved_vs_tier / tier_equiv_offload) * 100.0, 1) if tier_equiv_offload > 0 else 0.0,
                "pct_vs_opus": round((saved_vs_opus / opus_equiv_offload) * 100.0, 1) if opus_equiv_offload > 0 else 0.0,
                "weekly_actual_usd": projected_weekly_packrun,
                "weekly_tier_equiv_usd": round(tier_equiv_weekly, 2),
                "weekly_opus_equiv_usd": round(opus_equiv_weekly, 2),
                "weekly_saved_tier_usd": round(max(0.0, tier_equiv_weekly - projected_weekly_packrun), 2),
                "weekly_saved_opus_usd": round(max(0.0, opus_equiv_weekly - projected_weekly_packrun), 2),
                "ultra_quota_offload_pct": ultra_offload_pct,
                "by_ecosystem": savings_by_ecosystem,
            },
        },
        "daily_trend": daily_trend,
        "by_model": by_model,
        "provider_quotas": provider_quotas_out,
    }


def _invalidate_spend_guard_cache():
    with _SPEND_GUARD_LOCK:
        _SPEND_GUARD_CACHE["ts"] = 0.0
        _SPEND_GUARD_CACHE["data"] = None
        _SPEND_GUARD_CACHE["profile_sig"] = None
    with _CLAUDE_QUOTA_LOCK:
        _CLAUDE_QUOTA_CACHE["ts"] = 0.0
        _CLAUDE_QUOTA_CACHE["data"] = None
    with _ANTIGRAVITY_QUOTA_LOCK:
        _ANTIGRAVITY_QUOTA_CACHE["ts"] = 0.0
        _ANTIGRAVITY_QUOTA_CACHE["data"] = None
        _ANTIGRAVITY_QUOTA_CACHE["backoff_until"] = 0.0
    with _CODEX_QUOTA_LOCK:
        _CODEX_QUOTA_CACHE["ts"] = 0.0
        _CODEX_QUOTA_CACHE["data"] = None
        _CODEX_QUOTA_CACHE["backoff_until"] = 0.0


def _claude_desktop_usage_paths():
    paths = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        paths.append(pathlib.Path(appdata) / "Claude" / "plan-usage-history.json")
    home = pathlib.Path.home()
    paths.append(home / "AppData" / "Roaming" / "Claude" / "plan-usage-history.json")
    paths.append(home / "Library" / "Application Support" / "Claude" / "plan-usage-history.json")
    paths.append(home / ".config" / "Claude" / "plan-usage-history.json")
    return paths


def _save_claude_quota_snapshot(payload):
    if not isinstance(payload, dict):
        raise ValueError("JSON object expected")

    def _pct_or_none(val):
        if val is None or val == "":
            return None
        v = round(float(val), 1)
        if v < 0 or v > 500:
            raise ValueError("percentage out of range")
        return v

    five_h = _pct_or_none(payload.get("five_hour_pct"))
    seven_d = _pct_or_none(payload.get("seven_day_pct"))
    if five_h is None and seven_d is None:
        raise ValueError("five_hour_pct or seven_day_pct is required")

    snap = {
        "five_hour_pct": five_h,
        "seven_day_pct": seven_d,
        "five_hour_resets_at": str(payload.get("five_hour_resets_at") or "").strip() or None,
        "seven_day_resets_at": str(payload.get("seven_day_resets_at") or "").strip() or None,
        "extra_usage_usd": round(float(payload.get("extra_usage_usd")), 2) if payload.get("extra_usage_usd") not in (None, "") else None,
        "updated_at": _iso(_utcnow()),
    }
    WOLFEDEN_CLAUDE_QUOTA_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = WOLFEDEN_CLAUDE_QUOTA_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(snap, indent=2) + "\n", encoding="utf-8")
    tmp.replace(WOLFEDEN_CLAUDE_QUOTA_PATH)
    _invalidate_spend_guard_cache()
    return snap


def _fetch_claude_code_quota(force=False, now_epoch=None):
    """Read live Claude Code 5h/7d utilization via OAuth API, statusline file, or Claude Desktop cache."""
    now = time.time() if now_epoch is None else float(now_epoch)
    if not force:
        with _CLAUDE_QUOTA_LOCK:
            cached_ts = _CLAUDE_QUOTA_CACHE["ts"]
            cached_data = _CLAUDE_QUOTA_CACHE["data"]
        if cached_data is not None and (now - cached_ts) < 60.0:
            return dict(cached_data)

    sub_type = ""
    rate_tier = ""
    oauth_expired = False
    has_token = False
    access_token = None
    creds_path = pathlib.Path.home() / ".claude" / ".credentials.json"
    if creds_path.is_file():
        try:
            creds = json.loads(creds_path.read_text(encoding="utf-8"))
            oauth = creds.get("claudeAiOauth") if isinstance(creds, dict) else None
            if isinstance(oauth, dict):
                sub_type = str(oauth.get("subscriptionType") or "")
                rate_tier = str(oauth.get("rateLimitTier") or "")
                tok = oauth.get("accessToken")
                exp = oauth.get("expiresAt")
                has_token = bool(isinstance(tok, str) and tok.strip())
                exp_num = int(exp) if isinstance(exp, (int, float)) else None
                if not has_token or (exp_num is not None and exp_num <= int(now * 1000)):
                    oauth_expired = True
                else:
                    access_token = tok.strip()
        except (OSError, ValueError, TypeError):
            pass

    result = None

    # 1) Live Anthropic OAuth usage endpoint (rate-limited to avoid 429; persists good snapshots)
    with _CLAUDE_QUOTA_LOCK:
        last_oauth_try = float(_CLAUDE_QUOTA_CACHE.get("oauth_attempt_ts") or 0.0)
    if access_token and (force or (now - last_oauth_try) >= CLAUDE_OAUTH_POLL_SECONDS):
        with _CLAUDE_QUOTA_LOCK:
            _CLAUDE_QUOTA_CACHE["oauth_attempt_ts"] = now
        try:
            req = urllib.request.Request(
                "https://api.anthropic.com/api/oauth/usage",
                headers={
                    "Authorization": "Bearer " + access_token,
                    "anthropic-beta": "oauth-2025-04-20",
                    "User-Agent": "claude-code/2.1",
                },
                method="GET",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                if resp.status == 200:
                    payload = json.loads(resp.read().decode("utf-8"))
                    fh = payload.get("five_hour") if isinstance(payload, dict) else None
                    sd = payload.get("seven_day") if isinstance(payload, dict) else None
                    xu = payload.get("extra_usage") if isinstance(payload, dict) else None
                    fh_pct = float(fh["utilization"]) if isinstance(fh, dict) and fh.get("utilization") is not None else None
                    sd_pct = float(sd["utilization"]) if isinstance(sd, dict) and sd.get("utilization") is not None else None
                    xu_usd = None
                    if isinstance(xu, dict) and xu.get("used_credits") is not None:
                        xu_usd = round(float(xu["used_credits"]) / 100.0, 2)
                    if fh_pct is not None or sd_pct is not None:
                        result = {
                            "source": "claude_oauth",
                            "source_label": "Claude Code Live (OAuth)",
                            "live_available": True,
                            "is_stale": False,
                            "five_hour_pct": round(fh_pct, 1) if fh_pct is not None else None,
                            "five_hour_resets_at": fh.get("resets_at") if isinstance(fh, dict) else None,
                            "seven_day_pct": round(sd_pct, 1) if sd_pct is not None else None,
                            "seven_day_resets_at": sd.get("resets_at") if isinstance(sd, dict) else None,
                            "extra_usage_usd": xu_usd,
                            "updated_at": _iso(datetime.datetime.fromtimestamp(now, datetime.timezone.utc)),
                            "oauth_expired": False,
                            "subscription_type": sub_type,
                            "rate_limit_tier": rate_tier,
                            "hint": "",
                        }
                        try:
                            WOLFEDEN_CLAUDE_QUOTA_PATH.parent.mkdir(parents=True, exist_ok=True)
                            tmp_q = WOLFEDEN_CLAUDE_QUOTA_PATH.with_suffix(".tmp")
                            tmp_q.write_text(json.dumps({
                                "source": "claude_oauth",
                                "five_hour_pct": result["five_hour_pct"],
                                "seven_day_pct": result["seven_day_pct"],
                                "five_hour_resets_at": result["five_hour_resets_at"],
                                "seven_day_resets_at": result["seven_day_resets_at"],
                                "extra_usage_usd": xu_usd,
                                "updated_at": result["updated_at"],
                            }, indent=2) + "\n", encoding="utf-8")
                            tmp_q.replace(WOLFEDEN_CLAUDE_QUOTA_PATH)
                        except OSError:
                            pass
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                oauth_expired = True
        except (urllib.error.URLError, OSError, ValueError, TypeError):
            pass

    # 2) Live Claude Code statusline/cached OAuth snapshot file (~/.claude/wolfeden-claude-quota.json)
    if result is None and WOLFEDEN_CLAUDE_QUOTA_PATH.is_file():
        try:
            snap = json.loads(WOLFEDEN_CLAUDE_QUOTA_PATH.read_text(encoding="utf-8"))
            if isinstance(snap, dict):
                ts_dt = _parse_ts(snap.get("updated_at"))
                age_s = (now - ts_dt.timestamp()) if ts_dt is not None else (now - WOLFEDEN_CLAUDE_QUOTA_PATH.stat().st_mtime)
                if age_s <= CLAUDE_STATUSLINE_QUOTA_MAX_AGE_SECONDS:
                    snap_src = str(snap.get("source") or "claude_statusline")
                    lbl = "Claude Code Live (OAuth)" if snap_src == "claude_oauth" else "Claude Code Live (Status Hook)"
                    result = {
                        "source": snap_src,
                        "source_label": lbl,
                        "live_available": True,
                        "is_stale": False,
                        "five_hour_pct": snap.get("five_hour_pct"),
                        "five_hour_resets_at": snap.get("five_hour_resets_at"),
                        "seven_day_pct": snap.get("seven_day_pct"),
                        "seven_day_resets_at": snap.get("seven_day_resets_at"),
                        "extra_usage_usd": snap.get("extra_usage_usd"),
                        "updated_at": snap.get("updated_at") or _iso(_utcnow()),
                        "oauth_expired": oauth_expired,
                        "subscription_type": sub_type,
                        "rate_limit_tier": rate_tier,
                        "hint": "",
                    }
        except (OSError, ValueError, TypeError):
            pass

    # 3) Claude Desktop local plan-usage-history.json cache
    if result is None:
        for desk_path in _claude_desktop_usage_paths():
            if not desk_path.is_file():
                continue
            try:
                desk = json.loads(desk_path.read_text(encoding="utf-8"))
                samples = desk.get("samples") if isinstance(desk, dict) else None
                if isinstance(samples, list) and samples:
                    latest = samples[-1]
                    t_ms = latest.get("t") if isinstance(latest, dict) else None
                    u = latest.get("u") if isinstance(latest, dict) else None
                    if isinstance(t_ms, (int, float)) and isinstance(u, dict):
                        sample_epoch = float(t_ms) / 1000.0
                        age_s = max(0.0, now - sample_epoch)
                        is_stale = age_s > CLAUDE_DESKTOP_USAGE_MAX_AGE_SECONDS
                        sd_raw = u.get("sd")
                        fh_raw = u.get("fh") if u.get("fh") is not None else u.get("five_hour")
                        xu_raw = u.get("xu")
                        hint = ""
                        if is_stale:
                            age_h = age_s / 3600.0
                            age_lbl = ("%.1fd" % (age_h / 24.0)) if age_h >= 48 else ("%.0fh" % age_h)
                            hint = (
                                "Desktop cache is %s old%s. Run `claude /login` for live 5h/7d percentages."
                                % (age_lbl, " & OAuth token expired" if oauth_expired else "")
                            )
                        result = {
                            "source": "claude_desktop",
                            "source_label": "Claude Desktop Cache" if is_stale else "Claude Desktop Live",
                            "live_available": not is_stale,
                            "is_stale": is_stale,
                            "five_hour_pct": round(float(fh_raw), 1) if fh_raw is not None else None,
                            "five_hour_resets_at": None,
                            "seven_day_pct": round(float(sd_raw), 1) if sd_raw is not None else None,
                            "seven_day_resets_at": None,
                            "extra_usage_usd": round(float(xu_raw), 2) if xu_raw is not None else None,
                            "updated_at": _iso(datetime.datetime.fromtimestamp(sample_epoch, datetime.timezone.utc)),
                            "oauth_expired": oauth_expired,
                            "subscription_type": sub_type,
                            "rate_limit_tier": rate_tier,
                            "hint": hint,
                        }
                        break
            except (OSError, ValueError, TypeError):
                continue

    if result is None:
        result = {
            "source": "estimated_fallback",
            "source_label": "Local $ Equiv Fallback",
            "live_available": False,
            "is_stale": True,
            "five_hour_pct": None,
            "five_hour_resets_at": None,
            "seven_day_pct": None,
            "seven_day_resets_at": None,
            "extra_usage_usd": None,
            "updated_at": None,
            "oauth_expired": oauth_expired or not has_token,
            "subscription_type": sub_type,
            "rate_limit_tier": rate_tier,
            "hint": "Run `claude /login` so WolfeDen can read live 5-hour & 7-day Claude Code limits directly.",
        }

    with _CLAUDE_QUOTA_LOCK:
        _CLAUDE_QUOTA_CACHE["ts"] = now
        _CLAUDE_QUOTA_CACHE["data"] = dict(result)
    return result


# --- Realtime Antigravity (Gemini) quota via `agy usage --json` ----------------

_AGY_AUTH_ERROR_TOKENS = ("login", "unauthenticated", "unauthorized", "not signed in", "401", "403")
_AGY_RATE_LIMIT_TOKENS = ("429", "rate limit", "resource_exhausted", "too many requests")


def _run_agy_usage_cli(agy_bin, timeout=8.0):
    """Run `agy usage --json` and return (returncode, stdout, stderr). Never raises."""
    cmd = [str(agy_bin), "usage", "--json"]
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.run(cmd, **kwargs)
        returncode = proc.returncode if isinstance(proc.returncode, int) else 0
        return returncode, proc.stdout or "", proc.stderr or ""
    except subprocess.TimeoutExpired:
        return -1, "", "agy usage timed out after %ss" % timeout
    except (OSError, ValueError) as exc:
        return -1, "", str(exc)


def _parse_antigravity_usage_payload(payload):
    """Parse the JSON dict from `agy usage --json` into 5h/weekly quota percentages.

    Accepts the full CLI envelope ({"status": "SUCCESS", "command": {"data": {...}}})
    or a bare {"groups": [...]} dict. Returns None when no valid bucket parsed.
    """
    if not isinstance(payload, dict):
        return None
    status = payload.get("status")
    if status is not None and str(status).strip().upper() != "SUCCESS":
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        cmd_obj = payload.get("command")
        if isinstance(cmd_obj, dict) and isinstance(cmd_obj.get("data"), dict):
            data = cmd_obj["data"]
    groups_raw = data.get("groups") if isinstance(data, dict) else payload.get("groups")
    if not isinstance(groups_raw, list):
        return None
    parsed_groups = []
    for g in groups_raw:
        if not isinstance(g, dict):
            continue
        buckets = []
        buckets_raw = g.get("buckets") if isinstance(g.get("buckets"), list) else []
        for b in buckets_raw:
            if not isinstance(b, dict):
                continue
            rf = b.get("remaining_fraction")
            if isinstance(rf, bool) or not isinstance(rf, (int, float)):
                continue
            rf = max(0.0, min(1.0, float(rf)))
            buckets.append({
                "id": str(b.get("id") or "").strip(),
                "name": str(b.get("name") or "").strip(),
                "window": str(b.get("window") or "").strip(),
                "used_pct": round((1.0 - rf) * 100.0, 1),
                "remaining_pct": round(rf * 100.0, 1),
                "reset_time": str(b.get("reset_time") or "").strip() or None,
                "description": str(b.get("description") or "").strip(),
            })
        parsed_groups.append({
            "name": str(g.get("name") or "").strip(),
            "description": str(g.get("description") or "").strip(),
            "buckets": buckets,
        })
    primary = None
    for g in parsed_groups:
        if "gemini" in g["name"].lower():
            primary = g
            break
    if primary is None:
        for g in parsed_groups:
            if any(str(b.get("id") or "").lower().startswith("gemini-") for b in g["buckets"]):
                primary = g
                break
    if primary is None:
        for g in parsed_groups:
            if g["buckets"]:
                primary = g
                break
    if primary is None:
        return None
    five_h = None
    weekly = None
    for b in primary["buckets"]:
        bid = str(b.get("id") or "").lower()
        win = str(b.get("window") or "").lower()
        if five_h is None and (win == "5h" or "5h" in bid):
            five_h = b
        if weekly is None and (win in ("weekly", "7d") or "weekly" in bid):
            weekly = b
    if five_h is None and weekly is None:
        return None
    return {
        "five_hour_pct": five_h["used_pct"] if five_h is not None else None,
        "five_hour_remaining_pct": five_h["remaining_pct"] if five_h is not None else None,
        "five_hour_resets_at": five_h["reset_time"] if five_h is not None else None,
        "seven_day_pct": weekly["used_pct"] if weekly is not None else None,
        "seven_day_remaining_pct": weekly["remaining_pct"] if weekly is not None else None,
        "seven_day_resets_at": weekly["reset_time"] if weekly is not None else None,
        "groups": parsed_groups,
    }


def _fetch_antigravity_quota(force=False, now_epoch=None):
    """Read live Antigravity (Gemini) 5h/weekly quota via `agy usage --json`.

    Tier order: live CLI, persisted snapshot, then an honest "unavailable"
    result. Never fabricates heuristic percentages when no live source answered.
    """
    now = time.time() if now_epoch is None else float(now_epoch)
    if not force:
        with _ANTIGRAVITY_QUOTA_LOCK:
            cached_ts = _ANTIGRAVITY_QUOTA_CACHE["ts"]
            cached_data = _ANTIGRAVITY_QUOTA_CACHE["data"]
        if cached_data is not None and (now - cached_ts) < ANTIGRAVITY_QUOTA_CACHE_TTL_SECONDS:
            return copy.deepcopy(cached_data)

    result = None
    err_code = None
    auth_expired = False
    hint = ""
    agy_bin = None
    if _AGY_USAGE_SUBPROCESS_ENABLED:
        try:
            agy_bin = _providers._find_agy_bin()
        except Exception:
            agy_bin = None

    # Tier 1: live `agy usage --json`, polled at most every
    # ANTIGRAVITY_QUOTA_POLL_SECONDS with a backoff after any failure.
    if agy_bin:
        with _ANTIGRAVITY_QUOTA_LOCK:
            attempt_ts = float(_ANTIGRAVITY_QUOTA_CACHE.get("attempt_ts") or 0.0)
            backoff_until = float(_ANTIGRAVITY_QUOTA_CACHE.get("backoff_until") or 0.0)
        if force or (now >= backoff_until and (now - attempt_ts) >= ANTIGRAVITY_QUOTA_POLL_SECONDS):
            with _ANTIGRAVITY_QUOTA_LOCK:
                _ANTIGRAVITY_QUOTA_CACHE["attempt_ts"] = now
            returncode, stdout, stderr = _run_agy_usage_cli(agy_bin, timeout=8.0)
            parsed = None
            if returncode == 0:
                try:
                    parsed = _parse_antigravity_usage_payload(json.loads(stdout))
                except (ValueError, TypeError):
                    parsed = None
            if returncode == 0 and parsed is not None:
                now_iso = _iso(datetime.datetime.fromtimestamp(now, datetime.timezone.utc))
                result = {
                    "provider": "antigravity",
                    "source": "agy_cli",
                    "source_label": "Antigravity Live (agy CLI)",
                    "live_available": True,
                    "is_stale": False,
                    "five_hour_pct": parsed["five_hour_pct"],
                    "five_hour_remaining_pct": parsed["five_hour_remaining_pct"],
                    "five_hour_resets_at": parsed["five_hour_resets_at"],
                    "seven_day_pct": parsed["seven_day_pct"],
                    "seven_day_remaining_pct": parsed["seven_day_remaining_pct"],
                    "seven_day_resets_at": parsed["seven_day_resets_at"],
                    "groups": parsed["groups"],
                    "plan_type": "",
                    "credits": None,
                    "fetched_at": now_iso,
                    "updated_at": now_iso,
                    "auth_expired": False,
                    "error": None,
                    "hint": "",
                }
                with _ANTIGRAVITY_QUOTA_LOCK:
                    _ANTIGRAVITY_QUOTA_CACHE["backoff_until"] = 0.0
                try:
                    WOLFEDEN_ANTIGRAVITY_QUOTA_PATH.parent.mkdir(parents=True, exist_ok=True)
                    tmp = WOLFEDEN_ANTIGRAVITY_QUOTA_PATH.with_suffix(".tmp")
                    tmp.write_text(json.dumps({
                        "provider": "antigravity",
                        "source": "agy_cli",
                        "five_hour_pct": parsed["five_hour_pct"],
                        "five_hour_remaining_pct": parsed["five_hour_remaining_pct"],
                        "five_hour_resets_at": parsed["five_hour_resets_at"],
                        "seven_day_pct": parsed["seven_day_pct"],
                        "seven_day_remaining_pct": parsed["seven_day_remaining_pct"],
                        "seven_day_resets_at": parsed["seven_day_resets_at"],
                        "groups": parsed["groups"],
                        "plan_type": "",
                        "fetched_at": now_iso,
                        "updated_at": now_iso,
                    }, indent=2) + "\n", encoding="utf-8")
                    tmp.replace(WOLFEDEN_ANTIGRAVITY_QUOTA_PATH)
                except OSError:
                    pass
            else:
                combined = ("%s\n%s" % (stdout, stderr)).lower()
                if any(tok in combined for tok in _AGY_AUTH_ERROR_TOKENS):
                    auth_expired = True
                    err_code = "auth_required"
                    hint = "Run `agy login` so WolfeDen can read live Antigravity quota."
                elif any(tok in combined for tok in _AGY_RATE_LIMIT_TOKENS):
                    err_code = "rate_limited"
                    hint = "Antigravity quota endpoint rate-limited; retrying automatically after backoff."
                else:
                    err_code = "cli_error"
                    hint = "Could not read live quota from `agy usage --json`; verify `agy login --status`."
                with _ANTIGRAVITY_QUOTA_LOCK:
                    _ANTIGRAVITY_QUOTA_CACHE["backoff_until"] = now + ANTIGRAVITY_QUOTA_BACKOFF_SECONDS

    # Tier 2: persisted snapshot — fresh enough to still call "live", else clearly stale.
    if result is None and WOLFEDEN_ANTIGRAVITY_QUOTA_PATH.is_file():
        try:
            snap = json.loads(WOLFEDEN_ANTIGRAVITY_QUOTA_PATH.read_text(encoding="utf-8"))
            if isinstance(snap, dict):
                ts_dt = _parse_ts(snap.get("fetched_at") or snap.get("updated_at"))
                if ts_dt is not None:
                    age_s = now - ts_dt.timestamp()
                else:
                    age_s = now - WOLFEDEN_ANTIGRAVITY_QUOTA_PATH.stat().st_mtime
                if age_s <= ANTIGRAVITY_QUOTA_SNAPSHOT_MAX_AGE_SECONDS and (
                    snap.get("five_hour_pct") is not None or snap.get("seven_day_pct") is not None
                ):
                    fresh_cache = bool(err_code is None and not auth_expired and age_s <= ANTIGRAVITY_QUOTA_POLL_SECONDS * 2)
                    snap_ts = str(snap.get("fetched_at") or snap.get("updated_at") or "").strip() or None
                    if not fresh_cache and not hint:
                        age_h = max(0.0, age_s) / 3600.0
                        age_lbl = ("%.1fd" % (age_h / 24.0)) if age_h >= 48 else ("%.0fh" % age_h)
                        hint = "Antigravity quota snapshot is %s old. Run `agy login` for live 5h/weekly quota." % age_lbl
                    result = {
                        "provider": "antigravity",
                        "source": "agy_cli" if fresh_cache else "agy_cli_cache",
                        "source_label": "Antigravity Live (agy CLI)" if fresh_cache else "Antigravity Cached (stale)",
                        "live_available": bool(fresh_cache),
                        "is_stale": not fresh_cache,
                        "five_hour_pct": snap.get("five_hour_pct"),
                        "five_hour_remaining_pct": snap.get("five_hour_remaining_pct"),
                        "five_hour_resets_at": snap.get("five_hour_resets_at"),
                        "seven_day_pct": snap.get("seven_day_pct"),
                        "seven_day_remaining_pct": snap.get("seven_day_remaining_pct"),
                        "seven_day_resets_at": snap.get("seven_day_resets_at"),
                        "groups": snap.get("groups") if isinstance(snap.get("groups"), list) else [],
                        "plan_type": str(snap.get("plan_type") or ""),
                        "credits": None,
                        "fetched_at": snap_ts,
                        "updated_at": snap_ts,
                        "auth_expired": auth_expired,
                        "error": err_code,
                        "hint": hint,
                    }
        except (OSError, ValueError, TypeError):
            pass

    # Tier 3: honest "unavailable" — no fabricated numbers.
    if result is None:
        if _AGY_USAGE_SUBPROCESS_ENABLED and not agy_bin and err_code is None:
            err_code = "cli_missing"
            hint = "Install the Antigravity CLI (`agy`) and run `agy login` for live 5h/weekly quota."
        if not _AGY_USAGE_SUBPROCESS_ENABLED and err_code is None:
            err_code = "unavailable"
            hint = "Install the Antigravity CLI (`agy`) and run `agy login` for live 5h/weekly quota."
        result = {
            "provider": "antigravity",
            "source": "unavailable",
            "source_label": "Antigravity Quota Unavailable",
            "live_available": False,
            "is_stale": True,
            "five_hour_pct": None,
            "five_hour_remaining_pct": None,
            "five_hour_resets_at": None,
            "seven_day_pct": None,
            "seven_day_remaining_pct": None,
            "seven_day_resets_at": None,
            "groups": [],
            "plan_type": "",
            "credits": None,
            "fetched_at": None,
            "updated_at": None,
            "auth_expired": auth_expired,
            "error": err_code,
            "hint": hint,
        }

    with _ANTIGRAVITY_QUOTA_LOCK:
        _ANTIGRAVITY_QUOTA_CACHE["ts"] = now
        _ANTIGRAVITY_QUOTA_CACHE["data"] = copy.deepcopy(result)
    return result


# --- Realtime Codex (GPT) quota via the ChatGPT OAuth usage API ----------------


def _format_quota_window_label(window_seconds):
    """Short human label for a quota window in seconds (18000 -> "5h", 604800 -> "7d")."""
    try:
        s = float(window_seconds)
    except (TypeError, ValueError):
        return ""
    if s <= 0:
        return ""
    if s < 3600.0:
        return "%dm" % max(1, int(round(s / 60.0)))
    if s <= 3600.0:
        return "1h"
    if s <= 21600.0:
        return "%dh" % max(1, int(round(s / 3600.0)))
    if s <= 86400.0:
        return "24h" if s == 86400.0 else "%dh" % max(1, int(round(s / 3600.0)))
    return "%dd" % max(1, int(round(s / 86400.0)))


def _decode_jwt_payload_unverified(token):
    """Decode ONLY the middle segment of a JWT into its claims dict.

    The token string itself is never logged, returned or persisted; any failure
    yields {} so callers treat the claims as unknown.
    """
    if not isinstance(token, str) or not token.strip():
        return {}
    parts = token.strip().split(".")
    if len(parts) < 2:
        return {}
    try:
        raw = parts[1]
        pad = "=" * (-len(raw) % 4)
        claims = json.loads(base64.urlsafe_b64decode(raw + pad).decode("utf-8"))
        return claims if isinstance(claims, dict) else {}
    except (ValueError, TypeError):
        return {}


def _normalize_codex_window(win, now_epoch=None):
    """Normalize one Codex rate-limit window to pct/label/resets.

    Accepts the live wham/usage shape (used_percent, limit_window_seconds,
    reset_after_seconds, reset_at) and the rollout-JSONL shape (used_percent,
    window_minutes, resets_at). Returns None when the window is unusable.
    """
    if not isinstance(win, dict) or win.get("used_percent") is None:
        return None
    try:
        used = float(win.get("used_percent"))
    except (TypeError, ValueError):
        return None
    used_pct = round(max(0.0, min(500.0, used)), 1)
    remaining_pct = round(max(0.0, 100.0 - used_pct), 1)
    window_seconds = None
    raw_ws = win.get("limit_window_seconds")
    if isinstance(raw_ws, (int, float)) and not isinstance(raw_ws, bool):
        window_seconds = int(raw_ws)
    if window_seconds is None:
        raw_wm = win.get("window_minutes")
        if isinstance(raw_wm, (int, float)) and not isinstance(raw_wm, bool):
            window_seconds = int(float(raw_wm)) * 60
    if window_seconds is not None and window_seconds < 0:
        window_seconds = None
    window_label = _format_quota_window_label(window_seconds) if window_seconds else ""
    resets_at = None
    raw_reset = win.get("reset_at")
    if raw_reset is None:
        raw_reset = win.get("resets_at")
    if isinstance(raw_reset, (int, float)) and not isinstance(raw_reset, bool):
        ts_val = float(raw_reset)
        if ts_val > 1e12:
            ts_val = ts_val / 1000.0
        if ts_val > 0:
            try:
                resets_at = _iso(datetime.datetime.fromtimestamp(ts_val, datetime.timezone.utc))
            except (OSError, OverflowError, ValueError):
                resets_at = None
    elif isinstance(raw_reset, str) and raw_reset.strip():
        parsed_dt = _parse_ts(raw_reset)
        resets_at = _iso(parsed_dt) if parsed_dt is not None else raw_reset.strip()
    if resets_at is None and raw_reset is None:
        raw_ra = win.get("reset_after_seconds")
        if isinstance(raw_ra, (int, float)) and not isinstance(raw_ra, bool) and now_epoch is not None:
            try:
                reset_epoch = float(now_epoch) + float(raw_ra)
                resets_at = _iso(datetime.datetime.fromtimestamp(reset_epoch, datetime.timezone.utc))
            except (OSError, OverflowError, ValueError):
                resets_at = None
    return {
        "used_pct": used_pct,
        "remaining_pct": remaining_pct,
        "window_seconds": window_seconds,
        "window_label": window_label,
        "resets_at": resets_at,
    }


def _parse_codex_usage_payload(payload, now_epoch=None):
    """Parse the ChatGPT wham/usage JSON into 5h/weekly windows and safe credit flags.

    Only non-PII fields are kept — never email, user id, account id or token
    material. Returns None when neither rate-limit window could be normalized.
    """
    if not isinstance(payload, dict):
        return None
    plan_type = str(payload.get("plan_type") or "").strip()
    rl = payload.get("rate_limit")
    rl = rl if isinstance(rl, dict) else {}
    if not plan_type and rl.get("plan_type"):
        plan_type = str(rl.get("plan_type") or "").strip()
    primary = _normalize_codex_window(rl.get("primary_window") or rl.get("primary"), now_epoch=now_epoch)
    secondary = _normalize_codex_window(rl.get("secondary_window") or rl.get("secondary"), now_epoch=now_epoch)
    if primary is None and secondary is None:
        return None
    five_h_pct = None
    five_h_resets = None
    seven_d_pct = None
    seven_d_resets = None
    for w in (primary, secondary):
        if w is None or not w.get("window_seconds"):
            continue
        ws = w["window_seconds"]
        if ws <= 86400 and five_h_pct is None:
            five_h_pct = w["used_pct"]
            five_h_resets = w["resets_at"]
        elif 86400 < ws <= 777600 and seven_d_pct is None:
            seven_d_pct = w["used_pct"]
            seven_d_resets = w["resets_at"]
    credits = None
    credits_raw = payload.get("credits") if isinstance(payload.get("credits"), dict) else rl.get("credits")
    if isinstance(credits_raw, dict):
        credits = {
            "has_credits": credits_raw.get("has_credits"),
            "unlimited": credits_raw.get("unlimited"),
            "overage_limit_reached": credits_raw.get("overage_limit_reached"),
            "balance": credits_raw.get("balance"),
        }
    spend_control = None
    spend_raw = payload.get("spend_control")
    if isinstance(spend_raw, dict):
        spend_control = {
            "reached": spend_raw.get("reached"),
            "individual_limit": spend_raw.get("individual_limit"),
        }
    return {
        "plan_type": plan_type,
        "allowed": rl.get("allowed"),
        "limit_reached": rl.get("limit_reached"),
        "primary_window": primary,
        "secondary_window": secondary,
        "five_hour_pct": five_h_pct,
        "five_hour_resets_at": five_h_resets,
        "seven_day_pct": seven_d_pct,
        "seven_day_resets_at": seven_d_resets,
        "credits": credits,
        "spend_control": spend_control,
    }


_CODEX_SESSION_TAIL_BYTES = 262144
_CODEX_SESSION_SCAN_LIMIT = 10


def _read_codex_session_rate_limits(now_epoch=None):
    """Scan the newest Codex rollout JSONL files for the latest token_count rate_limits.

    Returns (parsed_dict, sample_epoch) or (None, None). Only quota percentages
    and reset timestamps are kept — never prompts, tokens or account identifiers.
    """
    now = time.time() if now_epoch is None else float(now_epoch)
    if not CODEX_SESSIONS_DIR.is_dir():
        return None, None
    try:
        all_files = list(CODEX_SESSIONS_DIR.rglob("*.jsonl"))
    except OSError:
        return None, None

    def _file_mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:
            return 0.0

    candidates = sorted(all_files, key=_file_mtime, reverse=True)[:_CODEX_SESSION_SCAN_LIMIT]
    best_epoch = None
    best_parsed = None
    for path in candidates:
        try:
            size = path.stat().st_size
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                if size > _CODEX_SESSION_TAIL_BYTES:
                    fh.seek(size - _CODEX_SESSION_TAIL_BYTES)
                    fh.readline()  # drop the partial line the byte tail cut through
                lines = fh.readlines()
            mtime = _file_mtime(path)
        except OSError:
            continue
        for line in lines:
            if '"rate_limits"' not in line:
                continue
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            rate_limits = None
            payload_obj = obj.get("payload")
            if obj.get("type") == "event_msg" and isinstance(payload_obj, dict) and payload_obj.get("type") == "token_count":
                if isinstance(payload_obj.get("rate_limits"), dict):
                    rate_limits = payload_obj.get("rate_limits")
            if rate_limits is None and isinstance(obj.get("rate_limits"), dict):
                rate_limits = obj.get("rate_limits")
            if rate_limits is None:
                continue
            parsed = _parse_codex_usage_payload({"rate_limit": rate_limits}, now_epoch=now)
            if parsed is None:
                continue
            ts_dt = _parse_ts(obj.get("timestamp"))
            sample_epoch = ts_dt.timestamp() if ts_dt is not None else mtime
            if best_epoch is None or sample_epoch > best_epoch:
                best_epoch = sample_epoch
                best_parsed = parsed
    if best_parsed is None:
        return None, None
    return best_parsed, best_epoch


def _fetch_codex_quota(force=False, now_epoch=None):
    """Read live Codex (GPT) plan quota via the ChatGPT OAuth usage API.

    Tier order: live OAuth endpoint, newest local rollout-JSONL rate_limits
    snapshot, persisted snapshot, then an honest "unavailable" result — never a
    fabricated estimate. Access tokens, refresh tokens and account ids are
    never logged, returned or persisted.
    """
    now = time.time() if now_epoch is None else float(now_epoch)
    if not force:
        with _CODEX_QUOTA_LOCK:
            cached_ts = _CODEX_QUOTA_CACHE["ts"]
            cached_data = _CODEX_QUOTA_CACHE["data"]
        if cached_data is not None and (now - cached_ts) < CODEX_QUOTA_CACHE_TTL_SECONDS:
            return copy.deepcopy(cached_data)

    oauth_expired = False
    err_code = None
    hint = ""
    auth_mode = ""
    plan_type = ""
    access_token = None
    account_id = None
    api_key_present = False
    result = None

    if CODEX_AUTH_PATH.is_file():
        try:
            auth = json.loads(CODEX_AUTH_PATH.read_text(encoding="utf-8"))
            if isinstance(auth, dict):
                auth_mode = str(auth.get("auth_mode") or "").strip()
                api_key_present = bool(str(auth.get("OPENAI_API_KEY") or "").strip())
                tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
                account_id = str(tokens.get("account_id") or "").strip() or None
                tok = tokens.get("access_token")
                if isinstance(tok, str) and tok.strip():
                    claims = _decode_jwt_payload_unverified(tok)
                    exp = claims.get("exp")
                    exp_num = int(exp) if isinstance(exp, (int, float)) and not isinstance(exp, bool) else None
                    if exp_num is not None and exp_num <= int(now):
                        oauth_expired = True
                    else:
                        access_token = tok.strip()
                    claim_auth = claims.get("https://api.openai.com/auth")
                    if isinstance(claim_auth, dict):
                        plan_type = str(claim_auth.get("chatgpt_plan_type") or "").strip()
        except (OSError, ValueError, TypeError):
            pass

    # Tier 1: live ChatGPT OAuth usage endpoint, polled at most every
    # CODEX_OAUTH_POLL_SECONDS with a backoff after auth/rate-limit failures.
    if access_token:
        with _CODEX_QUOTA_LOCK:
            last_oauth_try = float(_CODEX_QUOTA_CACHE.get("oauth_attempt_ts") or 0.0)
            backoff_until = float(_CODEX_QUOTA_CACHE.get("backoff_until") or 0.0)
        if force or (now >= backoff_until and (now - last_oauth_try) >= CODEX_OAUTH_POLL_SECONDS):
            with _CODEX_QUOTA_LOCK:
                _CODEX_QUOTA_CACHE["oauth_attempt_ts"] = now
            try:
                headers = {
                    "Authorization": "Bearer " + access_token,
                    "User-Agent": "codex-cli",
                    "Accept": "application/json",
                }
                if account_id:
                    headers["ChatGPT-Account-Id"] = account_id
                req = urllib.request.Request(CODEX_USAGE_API_URL, headers=headers, method="GET")
                with urllib.request.urlopen(req, timeout=6) as resp:
                    if resp.status == 200:
                        payload = json.loads(resp.read().decode("utf-8"))
                        parsed = _parse_codex_usage_payload(payload, now_epoch=now)
                        if parsed is not None:
                            if parsed.get("plan_type"):
                                plan_type = parsed["plan_type"]
                            now_iso = _iso(datetime.datetime.fromtimestamp(now, datetime.timezone.utc))
                            result = {
                                "provider": "codex",
                                "source": "codex_oauth",
                                "source_label": "Codex Live (OAuth)",
                                "live_available": True,
                                "is_stale": False,
                                "five_hour_pct": parsed["five_hour_pct"],
                                "five_hour_resets_at": parsed["five_hour_resets_at"],
                                "seven_day_pct": parsed["seven_day_pct"],
                                "seven_day_resets_at": parsed["seven_day_resets_at"],
                                "primary_window": parsed["primary_window"],
                                "secondary_window": parsed["secondary_window"],
                                "limit_reached": parsed["limit_reached"],
                                "allowed": parsed["allowed"],
                                "plan_type": plan_type,
                                "credits": parsed["credits"],
                                "spend_control": parsed["spend_control"],
                                "fetched_at": now_iso,
                                "updated_at": now_iso,
                                "oauth_expired": False,
                                "error": None,
                                "hint": "",
                            }
                            with _CODEX_QUOTA_LOCK:
                                _CODEX_QUOTA_CACHE["backoff_until"] = 0.0
                            try:
                                WOLFEDEN_CODEX_QUOTA_PATH.parent.mkdir(parents=True, exist_ok=True)
                                tmp = WOLFEDEN_CODEX_QUOTA_PATH.with_suffix(".tmp")
                                tmp.write_text(json.dumps({
                                    "provider": "codex",
                                    "source": "codex_oauth",
                                    "plan_type": plan_type,
                                    "five_hour_pct": result["five_hour_pct"],
                                    "five_hour_resets_at": result["five_hour_resets_at"],
                                    "seven_day_pct": result["seven_day_pct"],
                                    "seven_day_resets_at": result["seven_day_resets_at"],
                                    "primary_window": result["primary_window"],
                                    "secondary_window": result["secondary_window"],
                                    "limit_reached": result["limit_reached"],
                                    "allowed": result["allowed"],
                                    "credits": result["credits"],
                                    "spend_control": result["spend_control"],
                                    "fetched_at": now_iso,
                                    "updated_at": now_iso,
                                }, indent=2) + "\n", encoding="utf-8")
                                tmp.replace(WOLFEDEN_CODEX_QUOTA_PATH)
                            except OSError:
                                pass
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    oauth_expired = True
                    err_code = "auth_expired"
                    hint = "Codex OAuth token expired. Run `codex login` to refresh live quota."
                    wait_s = CODEX_OAUTH_BACKOFF_SECONDS
                elif exc.code == 429:
                    err_code = "rate_limited"
                    hint = "Codex usage endpoint rate-limited; backing off automatically."
                    wait_s = CODEX_OAUTH_BACKOFF_SECONDS
                    try:
                        ra_hdr = exc.headers.get("Retry-After") if exc.headers is not None else None
                        if ra_hdr:
                            wait_s = max(60.0, min(1800.0, float(ra_hdr)))
                    except (TypeError, ValueError):
                        pass
                else:
                    err_code = "http_%d" % exc.code
                    hint = "Codex usage API returned HTTP %d." % exc.code
                    wait_s = 120.0
                with _CODEX_QUOTA_LOCK:
                    _CODEX_QUOTA_CACHE["backoff_until"] = now + wait_s
            except (urllib.error.URLError, OSError, ValueError):
                err_code = "network_error"
                hint = "Could not reach Codex usage API."
                with _CODEX_QUOTA_LOCK:
                    _CODEX_QUOTA_CACHE["backoff_until"] = now + 120.0

    # Tier 2: newest local Codex rollout JSONL rate_limits snapshot.
    if result is None:
        try:
            sess_parsed, sample_epoch = _read_codex_session_rate_limits(now_epoch=now)
        except Exception:
            sess_parsed, sample_epoch = None, None
        if sess_parsed is not None and sample_epoch is not None:
            age_s = max(0.0, now - sample_epoch)
            if age_s <= CODEX_QUOTA_SNAPSHOT_MAX_AGE_SECONDS:
                is_stale = age_s > CODEX_SESSION_SNAPSHOT_MAX_AGE_SECONDS
                sample_iso = _iso(datetime.datetime.fromtimestamp(sample_epoch, datetime.timezone.utc))
                result = {
                    "provider": "codex",
                    "source": "codex_session",
                    "source_label": "Codex Live (Session Snapshot)" if not is_stale else "Codex Session Cache (stale)",
                    "live_available": not is_stale,
                    "is_stale": is_stale,
                    "five_hour_pct": sess_parsed.get("five_hour_pct"),
                    "five_hour_resets_at": sess_parsed.get("five_hour_resets_at"),
                    "seven_day_pct": sess_parsed.get("seven_day_pct"),
                    "seven_day_resets_at": sess_parsed.get("seven_day_resets_at"),
                    "primary_window": sess_parsed.get("primary_window"),
                    "secondary_window": sess_parsed.get("secondary_window"),
                    "limit_reached": sess_parsed.get("limit_reached"),
                    "allowed": sess_parsed.get("allowed"),
                    "plan_type": plan_type,
                    "credits": sess_parsed.get("credits"),
                    "fetched_at": sample_iso,
                    "updated_at": sample_iso,
                    "oauth_expired": oauth_expired,
                    "error": err_code,
                    "hint": hint,
                }

    # Tier 3: persisted snapshot — fresh enough to still call "live", else clearly stale.
    if result is None and WOLFEDEN_CODEX_QUOTA_PATH.is_file():
        try:
            snap = json.loads(WOLFEDEN_CODEX_QUOTA_PATH.read_text(encoding="utf-8"))
            if isinstance(snap, dict):
                ts_dt = _parse_ts(snap.get("fetched_at") or snap.get("updated_at"))
                if ts_dt is not None:
                    age_s = now - ts_dt.timestamp()
                else:
                    age_s = now - WOLFEDEN_CODEX_QUOTA_PATH.stat().st_mtime
                has_any_window = (
                    snap.get("five_hour_pct") is not None
                    or snap.get("seven_day_pct") is not None
                    or (isinstance(snap.get("primary_window"), dict) and snap["primary_window"].get("used_pct") is not None)
                )
                if age_s <= CODEX_QUOTA_SNAPSHOT_MAX_AGE_SECONDS and has_any_window:
                    fresh_cache = bool(err_code is None and not oauth_expired and age_s <= CODEX_OAUTH_POLL_SECONDS * 2)
                    snap_ts = str(snap.get("fetched_at") or snap.get("updated_at") or "").strip() or None
                    if not fresh_cache and not hint:
                        age_h = max(0.0, age_s) / 3600.0
                        age_lbl = ("%.1fd" % (age_h / 24.0)) if age_h >= 48 else ("%.0fh" % age_h)
                        hint = "Codex quota snapshot is %s old. Run `codex login` for live plan quota." % age_lbl
                    result = {
                        "provider": "codex",
                        "source": "codex_oauth" if fresh_cache else "codex_oauth_cache",
                        "source_label": "Codex Live (OAuth)" if fresh_cache else "Codex Cached (stale)",
                        "live_available": bool(fresh_cache),
                        "is_stale": not fresh_cache,
                        "five_hour_pct": snap.get("five_hour_pct"),
                        "five_hour_resets_at": snap.get("five_hour_resets_at"),
                        "seven_day_pct": snap.get("seven_day_pct"),
                        "seven_day_resets_at": snap.get("seven_day_resets_at"),
                        "primary_window": snap.get("primary_window") if isinstance(snap.get("primary_window"), dict) else None,
                        "secondary_window": snap.get("secondary_window") if isinstance(snap.get("secondary_window"), dict) else None,
                        "limit_reached": snap.get("limit_reached"),
                        "allowed": snap.get("allowed"),
                        "plan_type": str(snap.get("plan_type") or plan_type or ""),
                        "credits": snap.get("credits") if isinstance(snap.get("credits"), dict) else None,
                        "fetched_at": snap_ts,
                        "updated_at": snap_ts,
                        "oauth_expired": oauth_expired,
                        "error": err_code,
                        "hint": hint,
                    }
        except (OSError, ValueError, TypeError):
            pass

    # Tier 4: honest "unavailable" — no fabricated numbers.
    if result is None:
        if oauth_expired:
            err_code = err_code or "auth_expired"
            hint = hint or "Codex OAuth session expired. Run `codex login` to enable live quota."
        elif auth_mode == "api_key" or (api_key_present and not access_token):
            err_code = "api_key_mode"
            hint = "Codex is authenticated via API key (pay-as-you-go). Sign in with ChatGPT OAuth (`codex login`) for plan quota."
        elif not CODEX_AUTH_PATH.is_file():
            err_code = err_code or "not_authenticated"
            hint = hint or "Run `codex login` to authenticate Codex and enable live 5h/7d quota."
        else:
            err_code = err_code or "unavailable"
            hint = hint or "Codex live quota unavailable. Verify `codex login`."
        result = {
            "provider": "codex",
            "source": "unavailable",
            "source_label": "Codex Quota Unavailable",
            "live_available": False,
            "is_stale": True,
            "five_hour_pct": None,
            "five_hour_resets_at": None,
            "seven_day_pct": None,
            "seven_day_resets_at": None,
            "primary_window": None,
            "secondary_window": None,
            "limit_reached": None,
            "allowed": None,
            "plan_type": plan_type,
            "credits": None,
            "fetched_at": None,
            "updated_at": None,
            "oauth_expired": oauth_expired,
            "error": err_code,
            "hint": hint,
        }

    with _CODEX_QUOTA_LOCK:
        _CODEX_QUOTA_CACHE["ts"] = now
        _CODEX_QUOTA_CACHE["data"] = copy.deepcopy(result)
    return result


def _fetch_all_provider_quotas(force=False, now_epoch=None, claude_quota=None):
    """Unified realtime quota snapshot for claude, antigravity and codex.

    ``claude_quota`` accepts an already-fetched Claude quota dict so callers
    (e.g. _compute_spend_guard) never fetch the same feed twice.
    """
    cq = claude_quota if isinstance(claude_quota, dict) else _fetch_claude_code_quota(force=force, now_epoch=now_epoch)
    if not isinstance(cq, dict):
        cq = {}
    try:
        agy_q = _fetch_antigravity_quota(force=force, now_epoch=now_epoch)
    except Exception:
        agy_q = None
    if not isinstance(agy_q, dict):
        agy_q = {
            "provider": "antigravity",
            "source": "unavailable",
            "source_label": "Antigravity Quota Unavailable",
            "live_available": False,
            "is_stale": True,
            "five_hour_pct": None,
            "five_hour_remaining_pct": None,
            "five_hour_resets_at": None,
            "seven_day_pct": None,
            "seven_day_remaining_pct": None,
            "seven_day_resets_at": None,
            "groups": [],
            "plan_type": "",
            "credits": None,
            "fetched_at": None,
            "updated_at": None,
            "auth_expired": False,
            "error": "unavailable",
            "hint": "Install the Antigravity CLI (`agy`) and run `agy login` for live 5h/weekly quota.",
        }
    try:
        codex_q = _fetch_codex_quota(force=force, now_epoch=now_epoch)
    except Exception:
        codex_q = None
    if not isinstance(codex_q, dict):
        codex_q = {
            "provider": "codex",
            "source": "unavailable",
            "source_label": "Codex Quota Unavailable",
            "live_available": False,
            "is_stale": True,
            "five_hour_pct": None,
            "five_hour_resets_at": None,
            "seven_day_pct": None,
            "seven_day_resets_at": None,
            "primary_window": None,
            "secondary_window": None,
            "limit_reached": None,
            "allowed": None,
            "plan_type": "",
            "credits": None,
            "fetched_at": None,
            "updated_at": None,
            "oauth_expired": False,
            "error": "unavailable",
            "hint": "Run `codex login` to authenticate Codex and enable live 5h/7d quota.",
        }
    claude_live = bool(cq.get("live_available"))
    claude_oauth_expired = bool(cq.get("oauth_expired"))
    return {
        "claude": {
            "provider": "claude",
            "source": cq.get("source"),
            "source_label": cq.get("source_label"),
            "live_available": claude_live,
            "is_stale": bool(cq.get("is_stale")),
            "five_hour_pct": cq.get("five_hour_pct"),
            "five_hour_resets_at": cq.get("five_hour_resets_at"),
            "seven_day_pct": cq.get("seven_day_pct"),
            "seven_day_resets_at": cq.get("seven_day_resets_at"),
            "extra_usage_usd": cq.get("extra_usage_usd"),
            "plan_type": cq.get("subscription_type") or "",
            "rate_limit_tier": cq.get("rate_limit_tier") or "",
            "fetched_at": cq.get("updated_at"),
            "updated_at": cq.get("updated_at"),
            "oauth_expired": claude_oauth_expired,
            "error": "oauth_expired" if claude_oauth_expired else (None if claude_live else "unavailable"),
            "hint": cq.get("hint") or "",
        },
        "antigravity": agy_q,
        "codex": codex_q,
    }


_FAILOVER_LOCK = threading.Lock()
_FAILOVER_IN_FLIGHT = False
_LAST_HANDOFF_PATH = pathlib.Path.home() / ".claude" / "wolfeden-last-handoff.md"


def _clear_spend_guard_cache():
    with _SPEND_GUARD_LOCK:
        _SPEND_GUARD_CACHE["ts"] = 0.0
        _SPEND_GUARD_CACHE["data"] = None
        _SPEND_GUARD_CACHE["profile_sig"] = None


def _find_best_source_session(preferred_id=None):
    """Return (source, key, meta_dict) for the best active/recent Alpha or Claude session."""
    if preferred_id:
        try:
            src, key = _decode_session_id(str(preferred_id))
            meta, _items, _tot = _session_items(src, key, 0)
            return src, key, meta
        except Exception:
            pass
    cfg = _read_wolfeden_config()
    archived = set(_clean_archived_ids(cfg.get("archived_ids")))
    sessions = [s for s in _list_sessions() if s.get("id") not in archived and s.get("source") in ("claude", "harness")]
    if not sessions:
        return None, None, None

    def _rank(s):
        is_claude_src = 1 if s.get("source") == "claude" else 0
        is_alpha = 1 if (s.get("role") == "alpha" or "wolfe" in str(s.get("display_title") or s.get("label") or "").lower()) else 0
        is_running = 1 if s.get("status") == "running" else 0
        ts = str(s.get("updated_at") or s.get("started_at") or "")
        return (is_alpha, is_claude_src, is_running, ts)

    best = max(sessions, key=_rank)
    try:
        src, key = _decode_session_id(best["id"])
        meta, _items, _tot = _session_items(src, key, 0)
        return src, key, meta
    except Exception:
        return None, None, None


def _resolve_target_alpha(target_pack):
    """Pick the best registered Alpha matching target_pack (prefer custom Alphas like @fox over builtin)."""
    if not isinstance(target_pack, dict):
        return None
    pid = str(target_pack.get("id") or "").strip().lower()
    alpha_slot = str((target_pack.get("slots") or {}).get("alpha") or "").strip()
    alphas = _council.list_alphas()
    candidates = [a for a in alphas if str(a.get("pack_id") or "").strip().lower() == pid]
    if not candidates and alpha_slot:
        candidates = [a for a in alphas if str(a.get("model") or "").strip() == alpha_slot]
    if not candidates:
        return None
    candidates.sort(key=lambda a: (0 if not a.get("builtin") else 1, 0 if str(a.get("handle") or "") == "fox" else 1))
    return candidates[0]


def _spawn_failover_takeover(target_model, cwd, label, prompt_body, effort=""):
    """Launch a live takeover thread on target_model using streaming howl/packrun or WarmPool."""
    prompt_body = _prepend_alpha_standing_rule(prompt_body, "alpha")
    run_id = _new_run_id()
    now = _iso(_utcnow())
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    if str(target_model).startswith("claude-"):
        real_sid = str(uuid.uuid4())
        seed_meta = {
            "run_id": run_id,
            "label": label,
            "role": "alpha",
            "model": target_model,
            "resolved_model": _HARNESS_MODEL_MAP.get(target_model, target_model),
            "cwd": cwd,
            "permission_mode": "acceptEdits",
            "effort": effort or None,
            "pack_id": _providers.session_pack_id({"model": target_model}),
            "status": "running",
            "pid": None,
            "started_at": now,
            "updated_at": now,
            "finished_at": None,
            "exit_code": None,
            "duration_s": None,
            "session_id": real_sid,
            "usage": None,
        }
        (RUNS_DIR / ("%s.meta.json" % run_id)).write_text(json.dumps(seed_meta, indent=2) + "\n", encoding="utf-8")
        _WARM_POOL.send_message(
            session_key="harness:%s" % run_id,
            source="harness",
            session_id=real_sid,
            cwd=cwd,
            prompt_text=prompt_body,
            model=target_model,
            effort=effort,
            permission_mode="acceptEdits",
            run_id=run_id,
            label=label,
            new_session=True,
        )
        return run_id

    task_file = _write_temp_text(prompt_body)
    proc = _launch_worker(target_model, cwd, "acceptEdits", run_id, label, task_file, effort=effort, role="alpha")
    seed_meta = {
        "run_id": run_id,
        "label": label,
        "role": "alpha",
        "model": target_model,
        "resolved_model": _HARNESS_MODEL_MAP.get(target_model, target_model),
        "cwd": cwd,
        "permission_mode": "acceptEdits",
        "effort": effort or None,
        "pack_id": _providers.session_pack_id({"model": target_model}),
        "status": "running",
        "pid": proc.pid,
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "exit_code": None,
        "duration_s": None,
        "session_id": None,
        "usage": None,
    }
    meta_path = RUNS_DIR / ("%s.meta.json" % run_id)
    if not meta_path.exists():
        meta_path.write_text(json.dumps(seed_meta, indent=2) + "\n", encoding="utf-8")
    return run_id


def _trigger_pack_failover(reason="Quota threshold reached", source_session_id=None, manual=False):
    """Execute zero-Claude-token priority failover to the next enabled pack or apply exhaustion policy."""
    global _FAILOVER_IN_FLIGHT
    with _FAILOVER_LOCK:
        try:
            profiles_state = _providers.load_profiles_state()
            pol = profiles_state.get("failover_policy") or {}
            cur_id = profiles_state.get("active_profile_id")
            if pol.get("active_failover") and not manual:
                return {"ok": True, "already_active": True, **profiles_state}

            src, key, src_meta = _find_best_source_session(source_session_id)
            brief_text = ""
            cwd = _get_default_cwd()
            src_canonical = None
            if src and key:
                try:
                    draft = _draft_handoff_brief(src, key)
                    brief_text = str(draft.get("brief") or "").strip()
                    if draft.get("cwd") and pathlib.Path(draft["cwd"]).is_dir():
                        cwd = draft["cwd"]
                    src_canonical = (src_meta or {}).get("id") or ("%s:%s" % (src, key))
                except Exception:
                    pass
            if not brief_text:
                branch = _git_branch_for(cwd)[1] if cwd else ""
                brief_text = "# Context Handoff Brief\n- Working Directory: %s%s\n- Note: Triggered automatically to preserve subscription budget ($0 overage)." % (
                    cwd, (" (branch: %s)" % branch) if branch else ""
                )

            try:
                _LAST_HANDOFF_PATH.parent.mkdir(parents=True, exist_ok=True)
                _LAST_HANDOFF_PATH.write_text(brief_text + "\n", encoding="utf-8", newline="\n")
            except OSError:
                pass

            next_pack = _providers.next_failover_pack(cur_id, profiles_state)
            now = _iso(_utcnow())
            if next_pack is not None:
                target_model = (next_pack.get("slots") or {}).get("alpha") or "antigravity-pro"
                alpha = _resolve_target_alpha(next_pack)
                alpha_name = alpha["name"] if alpha else next_pack["name"]
                alpha_handle = alpha["handle"] if alpha else None
                persona_line = ("Identity: You are %s (@%s). %s\n" % (alpha_name, alpha_handle, alpha.get("persona_prompt") or "")) if alpha else ""
                takeover_label = "%s · Failover Takeover" % alpha_name
                takeover_prompt = (
                    "[WolfeDen Auto-Failover Takeover]\n"
                    "Reason: %s\n"
                    "%s"
                    "You are taking over as Alpha lead on Pack '%s' so the primary subscription spends $0 in overage.\n"
                    "Review the zero-token handoff context below, inspect git status/branch if needed, and share your immediate continuation plan.\n\n%s"
                ) % (reason, persona_line, next_pack["name"], brief_text)
                run_id = _spawn_failover_takeover(target_model, cwd, takeover_label, takeover_prompt)
                handoff_sid = "harness:%s" % run_id
                _providers.set_active_profile(profile_id=next_pack["id"])
                fo_record = {
                    "from_profile_id": cur_id,
                    "to_profile_id": next_pack["id"],
                    "to_profile_name": next_pack["name"],
                    "target_model": target_model,
                    "target_alpha": alpha_handle,
                    "target_alpha_name": alpha_name,
                    "handoff_session_id": handoff_sid,
                    "source_session_id": src_canonical,
                    "handoff_file": str(_LAST_HANDOFF_PATH),
                    "triggered_at": now,
                    "reason": reason,
                    "exhausted": False,
                    "action": "next_pack",
                }
                new_state = _providers.update_failover_policy({"active_failover": fo_record})
                _clear_spend_guard_cache()
                return {"ok": True, "handoff_session_id": handoff_sid, **new_state}

            action = pol.get("exhaustion_action") or "handoff_and_stop"
            if action == "continue_api":
                fb_model = pol.get("api_fallback_model") or "antigravity-pro"
                takeover_prompt = (
                    "[WolfeDen API Fallback Continuation]\n"
                    "Reason: %s (all priority packs reached limit; continuing on Cloud API model %s per user policy).\n"
                    "Pick up cleanly from the handoff brief below.\n\n%s"
                ) % (reason, fb_model, brief_text)
                run_id = _spawn_failover_takeover(fb_model, cwd, "Failover API Fallback (%s)" % fb_model, takeover_prompt)
                handoff_sid = "harness:%s" % run_id
                fo_record = {
                    "from_profile_id": cur_id,
                    "to_profile_id": None,
                    "to_profile_name": "Cloud API (%s)" % fb_model,
                    "target_model": fb_model,
                    "target_alpha": None,
                    "target_alpha_name": fb_model,
                    "handoff_session_id": handoff_sid,
                    "source_session_id": src_canonical,
                    "handoff_file": str(_LAST_HANDOFF_PATH),
                    "triggered_at": now,
                    "reason": reason,
                    "exhausted": True,
                    "action": "continue_api",
                }
                new_state = _providers.update_failover_policy({"active_failover": fo_record})
                _clear_spend_guard_cache()
                return {"ok": True, "handoff_session_id": handoff_sid, **new_state}

            fo_record = {
                "from_profile_id": cur_id,
                "to_profile_id": None,
                "to_profile_name": "Paused ($0 overage)",
                "target_model": None,
                "target_alpha": None,
                "target_alpha_name": None,
                "handoff_session_id": None,
                "source_session_id": src_canonical,
                "handoff_file": str(_LAST_HANDOFF_PATH),
                "triggered_at": now,
                "reason": reason,
                "exhausted": True,
                "action": "handoff_and_stop",
            }
            new_state = _providers.update_failover_policy({"active_failover": fo_record})
            _clear_spend_guard_cache()
            return {"ok": True, "paused": True, "handoff_file": str(_LAST_HANDOFF_PATH), **new_state}
        finally:
            _FAILOVER_IN_FLIGHT = False


def _return_from_failover(handoff_back=False):
    """Return active pack to #1 enabled pack and clear active failover state."""
    with _FAILOVER_LOCK:
        profiles_state = _providers.load_profiles_state()
        pol = profiles_state.get("failover_policy") or {}
        act_fo = pol.get("active_failover") if isinstance(pol, dict) else None
        top_pack = _providers.first_enabled_pack(profiles_state)
        if top_pack is not None:
            _providers.set_active_profile(profile_id=top_pack["id"])
        handoff_sid = None
        if handoff_back and isinstance(act_fo, dict) and act_fo.get("handoff_session_id") and top_pack is not None:
            try:
                src, key = _decode_session_id(act_fo["handoff_session_id"])
                draft = _draft_handoff_brief(src, key)
                cwd = draft.get("cwd") or _get_default_cwd()
                target_model = (top_pack.get("slots") or {}).get("alpha") or "claude-opus"
                prompt = (
                    "[WolfeDen Return Handoff]\n"
                    "Quota has reset. Resuming primary pack '%s' with context from failover session:\n\n%s"
                ) % (top_pack["name"], draft.get("brief") or "")
                run_id = _spawn_failover_takeover(target_model, cwd, "%s · Quota Reset Return" % top_pack["name"], prompt)
                handoff_sid = "harness:%s" % run_id
            except Exception:
                pass
        new_state = _providers.update_failover_policy({"active_failover": None})
        _clear_spend_guard_cache()
        return {"ok": True, "handoff_session_id": handoff_sid, **new_state}


_PLATFORM_DISPLAY_LABELS = {
    "claude": "Claude Code",
    "antigravity": "Antigravity (Gemini)",
    "codex": "Codex (OpenAI)",
    "openrouter": "OpenRouter",
    "local-basalt": "Local Basalt",
    "local-vllm": "Local vLLM",
}


def _pack_platform_id(pack):
    """Resolve the canonical platform id for a pack profile (alpha-slot model, else pack id)."""
    pack_d = pack if isinstance(pack, dict) else {}
    alpha_model = str(((pack_d.get("slots") or {}).get("alpha")) or "").strip()
    if alpha_model:
        return _providers.provider_for_model(alpha_model)
    pack_id = str(pack_d.get("id") or "").strip().lower()
    if pack_id in ("neon", "antigravity", "gemini"):
        return "antigravity"
    if pack_id in ("codex", "openai"):
        return "codex"
    if pack_id in ("openrouter", "hybrid"):
        return "openrouter"
    if pack_id == "local-basalt":
        return "local-basalt"
    if pack_id == "local-vllm":
        return "local-vllm"
    return "claude"


def _profiles_spend_guard_sig(profiles_state):
    """Lightweight hashable signature of the pack/priority config behind a cached guard."""
    state = profiles_state if isinstance(profiles_state, dict) else {}
    profiles = [p for p in (state.get("profiles") or []) if isinstance(p, dict)]
    rows = tuple(
        (
            str(p.get("id") or ""),
            bool(p.get("enabled", True)),
            str(((p.get("slots") or {}).get("alpha")) or ""),
        )
        for p in profiles
    )
    failover_policy = state.get("failover_policy")
    failover_policy = failover_policy if isinstance(failover_policy, dict) else {}
    return (
        str(state.get("active_profile_id") or ""),
        rows,
        bool(failover_policy.get("enabled", True)),
    )


def _resolve_priority_chain_packs(profiles_state):
    """Return (active_pack, enabled_packs_in_priority_order) from the profiles state.

    ``enabled_packs`` keeps the configured priority order (the profiles list order,
    which /api/profiles/reorder maintains); ``active_pack`` is guaranteed to appear
    in the returned chain even when it is disabled or missing from the enabled set.
    """
    state = profiles_state if isinstance(profiles_state, dict) else {}
    profiles = [p for p in (state.get("profiles") or []) if isinstance(p, dict)]
    enabled = [p for p in profiles if p.get("enabled", True)]
    if not enabled:
        enabled = profiles[:1]
    if not enabled:
        enabled = [dict(p) for p in _providers.DEFAULT_PROFILES[:1]]
    active_id = str(state.get("active_profile_id") or "").strip()
    if not active_id:
        # Defensive: an un-normalized state may lack active_profile_id; the default
        # project's model_stack_id maps 1:1 onto a profile id.
        try:
            proj_state = _projects.load_projects_state()
            projs = [p for p in ((proj_state or {}).get("projects") or []) if isinstance(p, dict)]
            stack_id = str((projs[0] if projs else {}).get("model_stack_id") or "").strip()
            if stack_id:
                for p in enabled:
                    if str(p.get("id") or "").strip() == stack_id:
                        active_id = stack_id
                        break
        except Exception:
            pass
    if not active_id:
        active_id = str(enabled[0].get("id") or "").strip()
    active_pack = next((p for p in enabled if str(p.get("id") or "").strip() == active_id), None)
    if active_pack is None:
        active_pack = next((p for p in profiles if str(p.get("id") or "").strip() == active_id), None)
    if active_pack is None:
        active_pack = enabled[0]
    chain = list(enabled)
    active_pid = str(active_pack.get("id") or "").strip()
    if active_pid and not any(str(p.get("id") or "").strip() == active_pid for p in chain):
        chain.insert(0, active_pack)
    return active_pack, chain


def _evaluate_platform_quota_status(
    platform,
    *,
    claude_state,
    provider_quotas,
    cloud_usage,
    agy_weekly_limit,
    codex_weekly_limit,
    warning_threshold=SPEND_WARNING_THRESHOLD_PCT,
):
    """Per-platform quota health for the priority chain (exhausted / warning_95 / healthy).

    claude, antigravity and codex carry subscription quota caps; openrouter and the
    local runtimes are uncapped (pay-as-you-go / $0) and always healthy.
    """
    plat = str(platform or "claude").strip().lower()
    cq = claude_state if isinstance(claude_state, dict) else {}
    pq_map = provider_quotas if isinstance(provider_quotas, dict) else {}
    cu_map = cloud_usage if isinstance(cloud_usage, dict) else {}

    def _num(val):
        if val is None or isinstance(val, bool):
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _result(live, source, source_label, fh_pct, fh_resets, sd_pct, sd_resets, peak, exhausted, warning_95, has_cap):
        exhausted = bool(exhausted)
        warning_95 = bool(warning_95)
        return {
            "quota_live": bool(live),
            "quota_source": source,
            "quota_source_label": source_label,
            "five_hour_pct": fh_pct,
            "five_hour_resets_at": fh_resets,
            "seven_day_pct": sd_pct,
            "seven_day_resets_at": sd_resets,
            "peak_pct": peak,
            "warning_95": warning_95,
            "exhausted": exhausted,
            "healthy": not exhausted,
            "has_quota_cap": bool(has_cap),
            "status": "exhausted" if exhausted else ("warning" if warning_95 else "healthy"),
        }

    if plat == "claude":
        peak = float(cq.get("peak_pct") or 0.0)
        exhausted = bool(cq.get("rate_limit_detected") or cq.get("limit_by_pct"))
        warning_95 = bool(peak >= warning_threshold or cq.get("rate_limit_detected"))
        return _result(
            cq.get("live"),
            cq.get("source"),
            cq.get("source_label"),
            cq.get("five_hour_pct"),
            cq.get("five_hour_resets_at"),
            cq.get("seven_day_pct"),
            cq.get("seven_day_resets_at"),
            peak,
            exhausted,
            warning_95,
            True,
        )

    if plat in ("antigravity", "codex"):
        pq_raw = pq_map.get(plat)
        pq = pq_raw if isinstance(pq_raw, dict) else {}
        cu_raw = cu_map.get(plat)
        cu = cu_raw if isinstance(cu_raw, dict) else {}
        weekly_limit = _num(agy_weekly_limit if plat == "antigravity" else codex_weekly_limit) or 0.0
        if pq.get("live_available"):
            fh = _num(pq.get("five_hour_pct"))
            sd = _num(pq.get("seven_day_pct"))
            if plat == "codex":
                pw = pq.get("primary_window")
                sw = pq.get("secondary_window")
                pw_used = _num(pw.get("used_pct")) if isinstance(pw, dict) else None
                sw_used = _num(sw.get("used_pct")) if isinstance(sw, dict) else None
                pcts = [v for v in (fh, sd, pw_used, sw_used) if v is not None]
                limit_flag = bool(pq.get("limit_reached") is True or pq.get("allowed") is False)
                peak = round(max(pcts + ([100.0] if limit_flag else [0.0])), 1)
                exhausted = bool(limit_flag or any(v >= 100.0 for v in pcts))
            else:
                pcts = [v for v in (fh, sd) if v is not None]
                peak = round(max(pcts), 1) if pcts else 0.0
                exhausted = any(v >= 100.0 for v in pcts)
            warning_95 = bool(exhausted or peak >= warning_threshold)
            default_source = "agy_cli" if plat == "antigravity" else "codex_oauth"
            default_label = "Antigravity Live (agy CLI)" if plat == "antigravity" else "Codex Live (OAuth)"
            return _result(
                True,
                pq.get("source") or default_source,
                pq.get("source_label") or default_label,
                pq.get("five_hour_pct"),
                pq.get("five_hour_resets_at"),
                pq.get("seven_day_pct"),
                pq.get("seven_day_resets_at"),
                peak,
                exhausted,
                warning_95,
                True,
            )
        # No live reading: estimate burn against the configured weekly $ cap.
        raw_est = cu.get("weekly_pct")
        if raw_est is None:
            raw_est = cu.get("total_weekly_pct")
        est = _num(raw_est) or 0.0
        if weekly_limit <= 0:
            est = 0.0
        peak = round(est, 1)
        exhausted = bool(weekly_limit > 0 and est >= 100.0)
        warning_95 = bool(weekly_limit > 0 and est >= warning_threshold)
        if plat == "antigravity":
            est_label = "Antigravity Est. ($%.0f/wk cap)" % weekly_limit
        else:
            est_label = "Codex Est. ($%.0f/wk cap)" % weekly_limit
        return _result(
            False,
            pq.get("source") or "estimated_fallback",
            pq.get("source_label") or est_label,
            None,
            None,
            None,
            None,
            peak,
            exhausted,
            warning_95,
            True,
        )

    # Uncapped platforms (openrouter pay-as-you-go, local GPU runtimes): always healthy.
    return _result(
        False,
        "payg" if plat == "openrouter" else "local",
        "Pay-as-you-go API" if plat == "openrouter" else "Local GPU ($0)",
        None,
        None,
        None,
        None,
        0.0,
        False,
        False,
        False,
    )


def _compute_spend_guard(
    cfg=None,
    usage_24h=None,
    usage_7d=None,
    now_epoch=None,
    force=False,
    harness_sessions=None,
    agy_sessions=None,
):
    """Compute the priority-pack chain quota state, 95% warning, auto Alpha-gated Low-Spend switch, and maintenance flag."""
    if cfg is None:
        cfg = _read_wolfeden_config()
    now = time.time() if now_epoch is None else float(now_epoch)

    def _safe_limit(raw_val, default_val):
        try:
            v = float(raw_val)
            return max(0.0, v)
        except (TypeError, ValueError):
            return default_val

    daily_limit = _safe_limit(cfg.get("claude_daily_limit_usd", DEFAULT_CLAUDE_DAILY_LIMIT_USD), DEFAULT_CLAUDE_DAILY_LIMIT_USD)
    weekly_limit = _safe_limit(cfg.get("claude_weekly_limit_usd", DEFAULT_CLAUDE_WEEKLY_LIMIT_USD), DEFAULT_CLAUDE_WEEKLY_LIMIT_USD)
    agy_weekly_limit, _ = _weekly_limit_for_platform("antigravity", cfg=cfg)
    codex_weekly_limit, _ = _weekly_limit_for_platform("codex", cfg=cfg)

    def _cached_guard_if_valid():
        with _SPEND_GUARD_LOCK:
            cached_ts = _SPEND_GUARD_CACHE["ts"]
            cached_data = _SPEND_GUARD_CACHE["data"]
            cached_profile_sig = _SPEND_GUARD_CACHE.get("profile_sig")
        if cached_data is not None and (now - cached_ts) < 15.0:
            if (
                bool(cached_data.get("manual_low_spend")) == bool(cfg.get("low_spend_mode", False))
                and bool(cached_data.get("maintenance_cfg")) == bool(cfg.get("maintenance_mode", False))
                and bool(cached_data.get("auto_switch")) == bool(cfg.get("low_spend_auto_switch", True))
                # A cap edited in cfg must never be masked by a cached guard from before the edit.
                and round(float(cached_data.get("daily_limit_usd") or 0.0), 2) == round(daily_limit, 2)
                and round(float(cached_data.get("weekly_limit_usd") or 0.0), 2) == round(weekly_limit, 2)
                and round(float(cached_data.get("antigravity_weekly_limit_usd") or 0.0), 2) == round(agy_weekly_limit, 2)
                and round(float(cached_data.get("codex_weekly_limit_usd") or 0.0), 2) == round(codex_weekly_limit, 2)
                # A guard computed under a different pack/priority configuration must
                # never be served. A missing (None) sig is a legacy cache entry (e.g.
                # tests that write only ts/data) and is treated as matching.
                and (
                    cached_profile_sig is None
                    or cached_profile_sig == _profiles_spend_guard_sig(_providers.load_profiles_state())
                )
            ):
                return dict(cached_data)
        return None

    use_cache = usage_24h is None and usage_7d is None
    if not force and use_cache:
        hit = _cached_guard_if_valid()
        if hit is not None:
            return hit

    compute_lock = _SPEND_GUARD_COMPUTE_LOCK if use_cache else None
    if compute_lock is not None:
        compute_lock.acquire()
    try:
        if not force and use_cache:
            hit = _cached_guard_if_valid()
            if hit is not None:
                return hit

        return _compute_spend_guard_unlocked(
            cfg=cfg,
            usage_24h=usage_24h,
            usage_7d=usage_7d,
            now=now,
            now_epoch=now_epoch,
            force=force,
            daily_limit=daily_limit,
            weekly_limit=weekly_limit,
            agy_weekly_limit=agy_weekly_limit,
            codex_weekly_limit=codex_weekly_limit,
            harness_sessions=harness_sessions,
            agy_sessions=agy_sessions,
        )
    finally:
        if compute_lock is not None:
            compute_lock.release()


def _compute_spend_guard_unlocked(
    *,
    cfg,
    usage_24h,
    usage_7d,
    now,
    now_epoch,
    force,
    daily_limit,
    weekly_limit,
    agy_weekly_limit,
    codex_weekly_limit,
    harness_sessions=None,
    agy_sessions=None,
):
    h_sessions = None
    if usage_24h is None or usage_7d is None:
        if harness_sessions is not None:
            h_sessions = list(harness_sessions)
        else:
            try:
                h_sessions = _list_harness_sessions()
            except Exception:
                h_sessions = []

    def _call_usage(win):
        try:
            return _compute_usage_report(win, harness_sessions=h_sessions)
        except TypeError:
            return _compute_usage_report(win)

    u24 = usage_24h if usage_24h is not None else _call_usage("24h")
    u7 = usage_7d if usage_7d is not None else _call_usage("7d")
    daily_usd = float((u24.get("summary") or {}).get("claude_api_equiv_usd") or 0.0)
    weekly_usd = float((u7.get("summary") or {}).get("claude_api_equiv_usd") or 0.0)

    fallback_daily_pct = round((daily_usd / daily_limit) * 100.0, 1) if daily_limit > 0 else 0.0
    fallback_weekly_pct = round((weekly_usd / weekly_limit) * 100.0, 1) if weekly_limit > 0 else 0.0

    quota = _fetch_claude_code_quota(force=force, now_epoch=now)
    provider_quotas = _fetch_all_provider_quotas(force=force, now_epoch=now, claude_quota=quota)
    live_quota = bool(quota.get("live_available"))
    fh_pct = quota.get("five_hour_pct")
    sd_pct = quota.get("seven_day_pct")

    extra_sessions = None
    if usage_24h is None and usage_7d is None:
        extra_sessions = []
        if agy_sessions is not None:
            extra_sessions.extend(agy_sessions)
        else:
            try:
                extra_sessions.extend(_agy_store.list_antigravity_sessions())
            except Exception:
                pass
        if h_sessions is not None:
            extra_sessions.extend(h_sessions)
        elif harness_sessions is not None:
            extra_sessions.extend(harness_sessions)
        else:
            try:
                extra_sessions.extend(_list_harness_sessions())
            except Exception:
                pass

    cloud_usage = _compute_platform_cloud_usage(
        usage_24h=u24,
        usage_7d=u7,
        quota=quota,
        cfg=cfg,
        now_epoch=now,
        extra_sessions=extra_sessions,
        provider_quotas=provider_quotas,
    )

    if live_quota:
        daily_pct = round(float(fh_pct), 1) if fh_pct is not None else 0.0
        weekly_pct = round(float(sd_pct), 1) if sd_pct is not None else 0.0
        limit_by_pct = (fh_pct is not None and float(fh_pct) >= 100.0) or (sd_pct is not None and float(sd_pct) >= 100.0)
    else:
        daily_pct = fallback_daily_pct
        weekly_pct = fallback_weekly_pct
        limit_by_pct = (daily_limit > 0 and daily_pct >= 100.0) or (weekly_limit > 0 and weekly_pct >= 100.0)

    rate_limit_detected = False
    if _has_claude_projects_root():
        for cs in _list_claude_sessions():
            if cs.get("rate_limit_hit") and cs.get("rate_limit_mtime"):
                if (now - float(cs["rate_limit_mtime"])) <= RATE_LIMIT_RECENT_SECONDS:
                    rate_limit_detected = True
                    break

    claude_peak_pct = max(daily_pct, weekly_pct, 100.0 if rate_limit_detected else 0.0)
    claude_limit_reached = bool(rate_limit_detected or limit_by_pct)
    claude_warning_95 = bool(claude_peak_pct >= SPEND_WARNING_THRESHOLD_PCT or rate_limit_detected)

    # --- Priority-pack chain: evaluate every enabled pack, not just Claude ---
    profiles_state = _providers.load_profiles_state()
    failover_pol = profiles_state.get("failover_policy") or dict(_providers.DEFAULT_FAILOVER_POLICY)
    profile_sig = _profiles_spend_guard_sig(profiles_state)
    active_pack_raw, enabled_packs = _resolve_priority_chain_packs(profiles_state)
    active_pid = str((active_pack_raw or {}).get("id") or "")

    claude_state = {
        "live": live_quota,
        "source": quota.get("source"),
        "source_label": quota.get("source_label"),
        "five_hour_pct": fh_pct,
        "five_hour_resets_at": quota.get("five_hour_resets_at"),
        "seven_day_pct": sd_pct,
        "seven_day_resets_at": quota.get("seven_day_resets_at"),
        "peak_pct": claude_peak_pct,
        "limit_by_pct": limit_by_pct,
        "rate_limit_detected": rate_limit_detected,
    }
    priority_chain = []
    for _idx, _pack in enumerate(enabled_packs):
        _platform = _pack_platform_id(_pack)
        _pid = str(_pack.get("id") or "")
        priority_chain.append({
            "pack_id": _pid,
            "pack_name": str(_pack.get("name") or _pid),
            "platform": _platform,
            "platform_label": _PLATFORM_DISPLAY_LABELS.get(_platform, _platform),
            "priority": _idx + 1,
            "is_active": _pid == active_pid,
            "is_primary": _pid == active_pid,
            "enabled": True,
            "alpha_model": str(((_pack.get("slots") or {}).get("alpha")) or ""),
            **_evaluate_platform_quota_status(
                _platform,
                claude_state=claude_state,
                provider_quotas=provider_quotas,
                cloud_usage=cloud_usage,
                agy_weekly_limit=agy_weekly_limit,
                codex_weekly_limit=codex_weekly_limit,
                warning_threshold=SPEND_WARNING_THRESHOLD_PCT,
            ),
        })

    primary_entry = next((e for e in priority_chain if e["is_active"]), None) or priority_chain[0]
    active_pack = {
        "id": primary_entry["pack_id"],
        "name": primary_entry["pack_name"],
        "platform": primary_entry["platform"],
        "platform_label": primary_entry["platform_label"],
        "alpha_model": primary_entry["alpha_model"],
    }
    active_platform = primary_entry["platform"]
    active_platform_label = primary_entry["platform_label"]

    failover_enabled = bool(failover_pol.get("enabled", True))
    failover_entries = [e for e in priority_chain if e["pack_id"] != primary_entry["pack_id"]]
    healthy_failover_entries = [e for e in failover_entries if e["healthy"]] if failover_enabled else []
    standby_exhausted_entries = [e for e in failover_entries if e["exhausted"]]
    exhausted_entries = [e for e in priority_chain if e["exhausted"]]
    exhausted_platforms = []
    for _e in exhausted_entries:
        if _e["platform"] not in exhausted_platforms:
            exhausted_platforms.append(_e["platform"])
    exhausted_packs = [e["pack_id"] for e in exhausted_entries]

    primary_exhausted = bool(primary_entry["exhausted"])
    primary_warning_95 = bool(primary_entry["warning_95"])
    primary_peak_pct = float(primary_entry["peak_pct"] or 0.0)
    chain_exhausted = bool(primary_exhausted and len(healthy_failover_entries) == 0)

    recommended_failover = None
    if (primary_exhausted or primary_warning_95) and healthy_failover_entries:
        recommended_failover = healthy_failover_entries[0]
    recommended_failover_pack = None
    if recommended_failover is not None:
        recommended_failover_pack = {
            "id": recommended_failover["pack_id"],
            "name": recommended_failover["pack_name"],
            "platform": recommended_failover["platform"],
            "platform_label": recommended_failover["platform_label"],
        }
    failover_recommended = bool(primary_exhausted and recommended_failover_pack is not None)

    # --- Low-Spend auto-trigger / auto-clear, now chain-aware ---
    low_spend_manual = bool(cfg.get("low_spend_mode", False))
    auto_switch = bool(cfg.get("low_spend_auto_switch", True))
    maint_cfg = bool(cfg.get("maintenance_mode", False))
    auto_triggered = bool(cfg.get("low_spend_auto_triggered", False))
    auto_cleared = False
    if chain_exhausted and auto_switch and not low_spend_manual:
        low_spend_manual = True
        auto_triggered = True
    elif auto_triggered and not chain_exhausted:
        # Auto-clear a stale auto-triggered Low-Spend once the primary/chain is
        # healthy again. NEVER clears a manual toggle (auto_triggered is False).
        low_spend_manual = False
        auto_triggered = False
        maint_cfg = False
        auto_cleared = True

    effective_low_spend = bool(low_spend_manual or (chain_exhausted and auto_switch))
    effective_maint = bool(effective_low_spend and maint_cfg)

    if effective_low_spend:
        low_spend_scope = "global"
    elif primary_exhausted:
        low_spend_scope = "platform:%s" % active_platform
    elif standby_exhausted_entries:
        low_spend_scope = "standby_exhausted"
    else:
        low_spend_scope = "none"

    # Persist the derived state only when it changed, so a clean config never
    # takes a noisy disk write on every poll.
    cur_state_sig = (
        bool(cfg.get("low_spend_mode", False)),
        bool(cfg.get("low_spend_auto_triggered", False)),
        str(cfg.get("low_spend_scope") or "none").strip().lower(),
        list(cfg.get("low_spend_exhausted_platforms") or []),
    )
    new_state_sig = (low_spend_manual, auto_triggered, low_spend_scope, exhausted_platforms)
    if cur_state_sig != new_state_sig or (auto_cleared and bool(cfg.get("maintenance_mode", False))):
        cfg_updates = {
            "low_spend_mode": low_spend_manual,
            "low_spend_auto_triggered": auto_triggered,
            "low_spend_scope": low_spend_scope,
            "low_spend_exhausted_platforms": exhausted_platforms,
            "low_spend_active_platform": active_platform,
        }
        if auto_cleared:
            cfg_updates["maintenance_mode"] = False
        try:
            _write_wolfeden_config(cfg_updates)
        except OSError:
            pass

    # --- Proactive failover: any capped primary platform at its threshold ---
    fo_thresh = float(failover_pol.get("threshold_pct") or 95.0)
    should_proactive_failover = bool(
        usage_24h is None
        and usage_7d is None
        and now_epoch is None
        and failover_pol.get("enabled", True)
        and not failover_pol.get("active_failover")
        and primary_entry["has_quota_cap"]
        and (primary_peak_pct >= fo_thresh or (active_platform == "claude" and rate_limit_detected))
    )
    global _FAILOVER_IN_FLIGHT
    if should_proactive_failover and not _FAILOVER_IN_FLIGHT:
        _FAILOVER_IN_FLIGHT = True
        reason = "%s quota reached %.0f%% (threshold %.0f%%)" % (active_pack["name"], primary_peak_pct, fo_thresh)
        threading.Thread(
            target=_trigger_pack_failover,
            kwargs={"reason": reason, "manual": False},
            daemon=True,
        ).start()

    # Quota-reset return readiness is measured on the pack the failover left.
    act_fo_pol = failover_pol.get("active_failover")
    act_fo_pol = act_fo_pol if isinstance(act_fo_pol, dict) else None
    from_pid = str((act_fo_pol or {}).get("from_profile_id") or "").strip()
    reset_peak_pct = claude_peak_pct
    from_platform = "claude"
    if from_pid:
        for _e in priority_chain:
            if _e["pack_id"] == from_pid:
                reset_peak_pct = float(_e["peak_pct"] or 0.0)
                from_platform = _e["platform"]
                break
    quota_reset_ready = bool(
        act_fo_pol
        and reset_peak_pct < max(10.0, fo_thresh - 15.0)
        and not (from_platform == "claude" and rate_limit_detected)
    )

    if active_platform == "claude":
        quality_warning = (
            "Alpha-gated Low-Spend Mode: Alpha (Opus, handoff at 45-50% ctx) is sole gate; Betas idle; "
            "Builders -> deepseek (2 tries -> glm -> Alpha); Reviewers -> glm-pro plan (git status + Must-fix / Scope-check / Verified); "
            "Qwen4 -> read-only/tests."
        )
    else:
        quality_warning = (
            "Alpha-gated Low-Spend Mode [primary pack: %s, scope: %s]: Alpha (%s, handoff at 45-50%% ctx) is sole gate; "
            "Betas idle; Builders -> deepseek (2 tries -> glm -> Alpha); Reviewers -> glm-pro plan "
            "(git status + Must-fix / Scope-check / Verified); Qwen4/local -> read-only/tests."
        ) % (active_pack["name"], low_spend_scope, active_pack["name"])

    data = {
        "quota_mode": "claude_code" if live_quota else "estimated_fallback",
        "quota_source": quota.get("source"),
        "quota_source_label": quota.get("source_label"),
        "quota_live": live_quota,
        "cloud_usage": cloud_usage,
        "provider_quotas": provider_quotas,
        "quota_is_stale": bool(quota.get("is_stale")),
        "quota_updated_at": quota.get("updated_at"),
        "quota_hint": quota.get("hint") or "",
        "oauth_expired": bool(quota.get("oauth_expired")),
        "subscription_type": quota.get("subscription_type") or "",
        "rate_limit_tier": quota.get("rate_limit_tier") or "",
        "five_hour_pct": fh_pct,
        "five_hour_resets_at": quota.get("five_hour_resets_at"),
        "seven_day_pct": sd_pct,
        "seven_day_resets_at": quota.get("seven_day_resets_at"),
        "claude_extra_usage_usd": quota.get("extra_usage_usd"),
        "daily_claude_usd": round(daily_usd, 2),
        "daily_limit_usd": round(daily_limit, 2),
        "daily_pct": daily_pct,
        "weekly_claude_usd": round(weekly_usd, 2),
        "weekly_limit_usd": round(weekly_limit, 2),
        "antigravity_weekly_limit_usd": round(agy_weekly_limit, 2),
        "codex_weekly_limit_usd": round(codex_weekly_limit, 2),
        "weekly_pct": weekly_pct,
        "fallback_daily_pct": fallback_daily_pct,
        "fallback_weekly_pct": fallback_weekly_pct,
        # Top-level quota views now describe the ACTIVE primary pack (backwards
        # compatible keys); the Claude-only readings stay under claude_*.
        "peak_pct": primary_peak_pct,
        "warning_95": primary_warning_95,
        "limit_reached": chain_exhausted,
        "rate_limit_detected": rate_limit_detected,
        "claude_peak_pct": claude_peak_pct,
        "claude_limit_reached": claude_limit_reached,
        "claude_warning_95": claude_warning_95,
        "manual_low_spend": low_spend_manual,
        "auto_switch": auto_switch,
        "auto_triggered": auto_triggered,
        "auto_cleared": auto_cleared,
        "effective_low_spend": effective_low_spend,
        "low_spend_scope": low_spend_scope,
        "exhausted_platforms": exhausted_platforms,
        "exhausted_packs": exhausted_packs,
        "maintenance_cfg": maint_cfg,
        "maintenance_mode": effective_maint,
        "active_pack": active_pack,
        "active_platform": active_platform,
        "active_platform_label": active_platform_label,
        "priority_chain": priority_chain,
        "healthy_failover_packs": [
            {
                "id": _e["pack_id"],
                "name": _e["pack_name"],
                "platform": _e["platform"],
                "platform_label": _e["platform_label"],
            }
            for _e in healthy_failover_entries
        ],
        "recommended_failover_pack": recommended_failover_pack,
        "failover_recommended": failover_recommended,
        "primary_peak_pct": primary_peak_pct,
        "primary_exhausted": primary_exhausted,
        "primary_warning_95": primary_warning_95,
        "primary_quota_live": bool(primary_entry["quota_live"]),
        "primary_quota_source": primary_entry["quota_source"],
        "primary_quota_source_label": primary_entry["quota_source_label"],
        "primary_five_hour_pct": primary_entry["five_hour_pct"],
        "primary_five_hour_resets_at": primary_entry["five_hour_resets_at"],
        "primary_seven_day_pct": primary_entry["seven_day_pct"],
        "primary_seven_day_resets_at": primary_entry["seven_day_resets_at"],
        "chain_exhausted": chain_exhausted,
        "failover_policy": failover_pol,
        "failover_threshold_pct": fo_thresh,
        "quota_reset_ready": quota_reset_ready,
        "alpha_sole_gate": True,
        "betas_idle": True,
        "builder_default_model": "deepseek",
        "builder_fallback_model": "glm",
        "builder_max_retries": 2,
        "reviewer_default_model": "glm-pro",
        "reviewer_contract": "git status + Must-fix / Scope-check / Verified",
        "scout_default_model": "local-vllm",
        "alpha_handoff_context_pct": 50,
        "max_wip_cards": 3,
        "quality_warning": quality_warning,
    }
    if usage_24h is None and usage_7d is None:
        with _SPEND_GUARD_LOCK:
            _SPEND_GUARD_CACHE["ts"] = now
            _SPEND_GUARD_CACHE["data"] = dict(data)
            _SPEND_GUARD_CACHE["profile_sig"] = profile_sig
    return data


def _summarize_spend_guard_for_usage(sg):
    """Concise spend-guard summary for /api/usage (never the full guard payload)."""
    if not isinstance(sg, dict):
        return {}
    return {
        "effective_low_spend": bool(sg.get("effective_low_spend")),
        "manual_low_spend": bool(sg.get("manual_low_spend")),
        "auto_triggered": bool(sg.get("auto_triggered")),
        "auto_switch": bool(sg.get("auto_switch")),
        "maintenance_mode": bool(sg.get("maintenance_mode")),
        "low_spend_scope": str(sg.get("low_spend_scope") or "none"),
        "active_pack": sg.get("active_pack"),
        "active_platform": sg.get("active_platform"),
        "active_platform_label": sg.get("active_platform_label"),
        "priority_chain": sg.get("priority_chain") or [],
        "exhausted_platforms": list(sg.get("exhausted_platforms") or []),
        "exhausted_packs": list(sg.get("exhausted_packs") or []),
        "healthy_failover_packs": list(sg.get("healthy_failover_packs") or []),
        "recommended_failover_pack": sg.get("recommended_failover_pack"),
        "failover_recommended": bool(sg.get("failover_recommended")),
        "primary_peak_pct": float(sg.get("primary_peak_pct") or 0.0),
        "peak_pct": float(sg.get("peak_pct") or 0.0),
        "warning_95": bool(sg.get("warning_95")),
        "limit_reached": bool(sg.get("limit_reached")),
    }


def _is_session_actively_running(s):
    """True when a session row's "running" label carries no terminal evidence behind it.

    Ghosts — status still "running" while the run already recorded an exit code with
    terminal usage, or a finished_at — must not count toward the Workload Guard.
    """
    if not isinstance(s, dict):
        return False
    if str(s.get("status") or "").strip().lower() != "running":
        return False
    if _harness_has_finished_at(s):
        return False
    if _harness_has_exit_code(s) and _harness_has_terminal_usage(s):
        return False
    return True


def _is_claude_session(s):
    """True when a session row is a Claude session (credits, model name or provider)."""
    if not isinstance(s, dict):
        return False
    m_name = str(s.get("resolved_model") or s.get("model") or "").lower()
    if m_name.startswith("claude"):
        return True
    if s.get("uses_claude_credits") or s.get("uses_claude_model"):
        return True
    return str(s.get("provider_id") or "").strip().lower() == "claude"


def _is_paid_api_session(s):
    """True when a session row bills through a paid API ("api", "claude_api", "openrouter_api", ...)."""
    if not isinstance(s, dict):
        return False
    b_src = str(s.get("billing_source") or "").strip().lower()
    return b_src == "api" or b_src.endswith("_api")


def _compute_workload_guard(cfg=None, sessions=None, tasks_payload=None, spend_guard=None, now_epoch=None):
    """Detect task over-leverage, dropped/unattended WIP tasks, launch bursts, and accelerating burn rate."""
    if cfg is None:
        cfg = _read_wolfeden_config()
    now = time.time() if now_epoch is None else float(now_epoch)
    enabled = bool(cfg.get("overload_guard_enabled", DEFAULT_OVERLOAD_GUARD_ENABLED))

    def _safe_int(raw_val, default_val, lo, hi):
        try:
            v = int(raw_val)
            return max(lo, min(hi, v))
        except (TypeError, ValueError):
            return default_val

    def _safe_float(raw_val, default_val, lo, hi):
        try:
            v = float(raw_val)
            return round(max(lo, min(hi, v)), 2)
        except (TypeError, ValueError):
            return default_val

    max_running = _safe_int(cfg.get("overload_max_running", DEFAULT_OVERLOAD_MAX_RUNNING), DEFAULT_OVERLOAD_MAX_RUNNING, 1, 50)
    max_wip_tasks = _safe_int(cfg.get("overload_max_wip_tasks", DEFAULT_OVERLOAD_MAX_WIP_TASKS), DEFAULT_OVERLOAD_MAX_WIP_TASKS, 1, 50)
    max_queued_tasks = _safe_int(cfg.get("overload_max_queued_tasks", DEFAULT_OVERLOAD_MAX_QUEUED_TASKS), DEFAULT_OVERLOAD_MAX_QUEUED_TASKS, 1, 100)
    burst_10m = _safe_int(cfg.get("overload_burst_10m", DEFAULT_OVERLOAD_BURST_10M), DEFAULT_OVERLOAD_BURST_10M, 1, 30)
    burn_rate_limit = _safe_float(cfg.get("overload_burn_rate_usd_hr", DEFAULT_OVERLOAD_BURN_RATE_USD_HR), DEFAULT_OVERLOAD_BURN_RATE_USD_HR, 0.0, 500.0)

    if spend_guard is None:
        spend_guard = _compute_spend_guard(cfg=cfg, now_epoch=now)
    if sessions is None:
        sessions = _list_sessions()
    if tasks_payload is None:
        tasks_payload = _list_tasks()

    low_spend_on = bool(spend_guard.get("effective_low_spend"))
    eff_max_running = min(max_running, 3) if low_spend_on else max_running
    eff_max_wip = min(max_wip_tasks, 3) if low_spend_on else max_wip_tasks

    running_sessions = [s for s in sessions if _is_session_actively_running(s)]
    running_agents = len(running_sessions)
    running_claude = 0
    running_pups = 0
    running_betas = 0
    running_alphas = 0
    for s in running_sessions:
        if _is_claude_session(s):
            running_claude += 1
        role_tok = str(s.get("role") or "").strip().lower()
        if role_tok in ("alpha", "orchestrator"):
            running_alphas += 1
        elif role_tok in ("beta", "manager"):
            running_betas += 1
        elif role_tok in ("pup", "worker", "reviewer", "scout"):
            running_pups += 1

    running_paid_api = [s for s in running_sessions if not _is_claude_session(s) and _is_paid_api_session(s)]
    active_non_claude_providers = set()
    for s in running_paid_api:
        prov_tok = str(_provider_for_session(s) or "").strip().lower()
        if prov_tok:
            active_non_claude_providers.add(prov_tok)

    tasks = list((tasks_payload or {}).get("tasks") or [])
    in_progress_tasks = 0
    queued_tasks = 0
    blocked_tasks = 0
    unattended_wip_tasks = 0
    running_ids = {s.get("id") for s in running_sessions if s.get("id")}

    for t in tasks:
        st = str(t.get("status") or "").strip().lower()
        if st == "in_progress":
            in_progress_tasks += 1
            tid = str(t.get("thread_id") or "").strip()
            if tid not in running_ids:
                upd_dt = _parse_ts(t.get("updated_at") or "")
                if not tid or upd_dt is None or (now - upd_dt.timestamp()) >= STALE_WIP_TASK_SECONDS:
                    unattended_wip_tasks += 1
        elif st == "queued":
            queued_tasks += 1
        elif st == "blocked":
            blocked_tasks += 1

    cutoff_10m = now - 600.0
    cutoff_1h = now - 3600.0
    with _RECENT_LAUNCH_LOCK:
        _RECENT_LAUNCH_TS[:] = [ts for ts in _RECENT_LAUNCH_TS if ts >= cutoff_10m]
        in_mem_10m = len(_RECENT_LAUNCH_TS)

    harness_started_10m = 0
    recent_1h_claude_usd = 0.0
    recent_1h_active_api_usd = 0.0
    for s in sessions:
        sid = str(s.get("id") or "")
        if sid.startswith("harness:"):
            st_dt = _parse_ts(s.get("started_at") or "")
            if st_dt is not None and st_dt.timestamp() >= cutoff_10m:
                harness_started_10m += 1
        upd_dt = _parse_ts(s.get("updated_at") or "")
        if upd_dt is not None and upd_dt.timestamp() >= cutoff_1h:
            cost_val = float((s.get("stats") or {}).get("est_cost_usd") or 0.0)
            if cost_val > 0.0:
                if _is_claude_session(s):
                    recent_1h_claude_usd += cost_val
                elif _is_paid_api_session(s):
                    prov_tok = str(_provider_for_session(s) or "").strip().lower()
                    if prov_tok and prov_tok in active_non_claude_providers:
                        recent_1h_active_api_usd += cost_val

    recent_launches_10m = max(in_mem_10m, harness_started_10m)
    daily_usd = float(spend_guard.get("daily_claude_usd") or 0.0)
    daily_pace_usd_hr = round(daily_usd / 24.0, 2) if daily_usd > 0 else 0.0
    # Burn rates only count while something is actually running: idle history and the
    # daily pace of a day with no live Claude threads must not trip fast_burn.
    claude_burn_rate_usd_hr = round(max(recent_1h_claude_usd, daily_pace_usd_hr), 2) if running_claude > 0 else 0.0
    api_burn_rate_usd_hr = round(recent_1h_active_api_usd, 2) if running_paid_api else 0.0
    burn_rate_usd_hr = round(claude_burn_rate_usd_hr + api_burn_rate_usd_hr, 2)
    peak_pct = float(spend_guard.get("peak_pct") or 0.0)

    reasons = []
    if running_agents >= eff_max_running:
        sev = "critical" if running_agents >= (eff_max_running + 2) else "warn"
        reasons.append({
            "code": "running_agents",
            "severity": sev,
            "message": f"{running_agents} agents running concurrently (limit {eff_max_running}) — high risk of context thrashing or runaway usage.",
        })
    if in_progress_tasks >= eff_max_wip:
        sev = "critical" if in_progress_tasks >= (eff_max_wip + 3) else "warn"
        reasons.append({
            "code": "wip_tasks",
            "severity": sev,
            "message": f"{in_progress_tasks} tasks marked In-Progress (limit {eff_max_wip}) — ask your Alpha/Beta to finish or re-queue before starting more.",
        })
    if unattended_wip_tasks >= 2:
        reasons.append({
            "code": "unattended_wip",
            "severity": "warn",
            "message": f"{unattended_wip_tasks} In-Progress tasks have no active running agent — risk of being accidentally dropped.",
        })
    if queued_tasks >= max_queued_tasks:
        reasons.append({
            "code": "queued_tasks",
            "severity": "warn",
            "message": f"{queued_tasks} tasks piled up in Queued (threshold {max_queued_tasks}) — triage backlog with your Alpha.",
        })
    if recent_launches_10m >= burst_10m:
        reasons.append({
            "code": "burst_launches",
            "severity": "warn",
            "message": f"{recent_launches_10m} tasks/agents fired in the last 10 minutes — rapid bursts can outpace Alpha/Beta triage.",
        })
    claude_fast_burn = running_claude > 0 and (
        (burn_rate_limit > 0 and claude_burn_rate_usd_hr >= burn_rate_limit)
        or (running_claude >= 3 and peak_pct >= 75.0)
    )
    api_fast_burn = bool(running_paid_api) and burn_rate_limit > 0 and api_burn_rate_usd_hr >= burn_rate_limit
    if claude_fast_burn:
        sev = "critical" if (peak_pct >= 85.0 or (burn_rate_limit > 0 and claude_burn_rate_usd_hr >= burn_rate_limit * 1.5)) else "warn"
        reasons.append({
            "code": "fast_burn",
            "severity": sev,
            "message": f"Usage accelerating (~${claude_burn_rate_usd_hr:.2f}/hr, {running_claude} concurrent Claude threads at {peak_pct:.0f}% quota) — risk of burning through limits early.",
        })
    elif api_fast_burn:
        sev = "critical" if (burn_rate_limit > 0 and api_burn_rate_usd_hr >= burn_rate_limit * 1.5) else "warn"
        reasons.append({
            "code": "fast_burn",
            "severity": sev,
            "message": f"Usage accelerating (~${api_burn_rate_usd_hr:.2f}/hr, {len(running_paid_api)} concurrent paid API threads) — risk of burning through the API budget early.",
        })

    overloaded = bool(enabled and reasons)
    if not overloaded:
        level = "ok"
        summary = ""
        recommendation = ""
    else:
        level = "critical" if any(r.get("severity") == "critical" for r in reasons) else "warn"
        summary = f"Over-leveraged: {len(reasons)} guardrails tripped ({running_agents} running · {in_progress_tasks} WIP · ~${burn_rate_usd_hr:.2f}/hr)."
        recommendation = "Ask your active Alpha/Beta to prioritize, re-queue excess WIP, or pause low-priority Pups before launching more."

    return {
        "enabled": enabled,
        "overloaded": overloaded,
        "level": level,
        "summary": summary,
        "recommendation": recommendation,
        "counts": {
            "running_agents": running_agents,
            "running_claude": running_claude,
            "running_alphas": running_alphas,
            "running_betas": running_betas,
            "running_pups": running_pups,
            "in_progress_tasks": in_progress_tasks,
            "unattended_wip_tasks": unattended_wip_tasks,
            "queued_tasks": queued_tasks,
            "blocked_tasks": blocked_tasks,
            "recent_launches_10m": recent_launches_10m,
            "burn_rate_usd_hr": burn_rate_usd_hr,
            "peak_quota_pct": round(peak_pct, 1),
        },
        "limits": {
            "max_running": eff_max_running,
            "configured_max_running": max_running,
            "max_wip_tasks": eff_max_wip,
            "configured_max_wip_tasks": max_wip_tasks,
            "max_queued_tasks": max_queued_tasks,
            "burst_10m": burst_10m,
            "burn_rate_usd_hr": burn_rate_limit,
        },
        "reasons": reasons,
    }


# --- transcript normalization ---------------------------------------------------------


def _clip(text, limit):
    if not isinstance(text, str):
        return ""
    return text if len(text) <= limit else text[:limit]


def _result_text(content):
    """Flatten a tool_result content (string or list of blocks) into text."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(block.get("type"), str):
                    parts.append("[%s]" % block["type"])
        return "\n".join(parts)
    if content is None:
        return ""
    return json.dumps(content, ensure_ascii=False)


def _detect_skill_invocation(name, tool_input):
    """Return the skill name a tool call loads or invokes, or None (cross-provider)."""
    return _agy_store.detect_skill_invocation(name, tool_input)


def _tool_summary(name, tool_input):
    """Concise human-readable one-line description of a tool call."""
    return _agy_store.format_tool_summary(name, tool_input, max_len=90)


def _decode_session_id(raw_segment):
    """Decode raw URL-encoded session id into (source, key), refusing traversal."""
    token = urllib.parse.unquote(raw_segment)
    if token.startswith("claude:"):
        payload = token[len("claude:"):]
        if not payload or len(payload) > 4096 or not re.match(r"^[A-Za-z0-9_-]+$", payload):
            raise ValueError("bad session id")
        padding = "=" * (-len(payload) % 4)
        try:
            rel = base64.urlsafe_b64decode(payload + padding).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("bad session id") from exc
        return "claude", rel
    if token.startswith("harness:"):
        run_id = token[len("harness:"):]
        if not _ID_RE.match(run_id) or ".." in run_id:
            raise ValueError("bad run id")
        return "harness", run_id
    if token.startswith("antigravity:"):
        conv_id = token[len("antigravity:"):]
        if not _ID_RE.match(conv_id) or ".." in conv_id:
            raise ValueError("bad antigravity session id")
        return "antigravity", conv_id
    raise ValueError("bad session id")


def _resolve_claude_path(rel):
    """Resolve a decoded relative transcript path under a known projects root.

    The relative segment is validated first, then every known root is tried and the
    resolved path must stay inside that root (the same containment rule as before,
    applied per root). A path that escapes every root is refused.
    """
    if not isinstance(rel, str) or not rel or "\\" in rel or rel.startswith("/"):
        raise LookupError("bad session path")
    # Non-default roots carry a `_root/<tag>/` prefix (see encode_transcript_id).
    # Strip a recognised tag, then validate and resolve the bare path.
    tag, bare = _split_root_tag(rel)
    if ".." in bare.split("/") or not bare.endswith(".jsonl"):
        raise LookupError("bad session path")
    if not all(part.strip() == part and part not in ("", ".", "..") for part in bare.split("/")):
        raise LookupError("bad session path")
    for index, candidate_root in enumerate(_claude_projects_roots()):
        if tag is None:
            if index != 0:
                continue  # untagged ids belong to the default root only
        elif _root_tag(candidate_root) != tag:
            continue
        try:
            base = candidate_root.resolve()
            target = (base / bare).resolve()
        except OSError:
            continue
        if target != base and base not in target.parents:
            continue
        if target.is_file():
            return target
    raise LookupError("session not found")


def _coerce_text(value):
    """Unwrap PowerShell ETS NoteProperty dicts ({"value": "..."}) or values to str."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and isinstance(value.get("value"), str):
        return value["value"]
    return json.dumps(value, ensure_ascii=False)


_TEAMMATE_MSG_RE = re.compile(
    r"^\s*<(?:teammate|agent)-message\b([^>]*)>([\s\S]*?)</(?:teammate|agent)-message>\s*$",
    re.I,
)
_ATTR_SENDER_RE = re.compile(r'\b(?:teammate_id|from|sender|name)\s*=\s*"([^"]+)"', re.I)
_HOST_MSG_RE = re.compile(
    r"^\s*\[Message\]\s+[^\n]*?\bsender=([^\s\]]+)[^\n]*?\bcontent=([\s\S]*)$"
)
_FROM_HANDLE_RE = re.compile(
    r"^\s*(?:\[From\s+@([a-z0-9_-]{2,30})\]|From\s+@([a-z0-9_-]{2,30}):|Message\s+from\s+([A-Za-z][A-Za-z0-9 _.-]{1,32}):)",
    re.I,
)


def _resolve_agent_sender_label(raw_sender, name_map=None):
    raw = str(raw_sender or "").strip()
    if not raw:
        return None
    nmap = name_map if isinstance(name_map, dict) else _SESSION_NAME_MAP
    cand = raw.lstrip("@")
    for key in (raw, cand, f"antigravity:{cand}", f"harness:{cand}"):
        if key in nmap and nmap[key]:
            return nmap[key]
    if cand.startswith("local_") and cand[6:] in nmap:
        return nmap[cand[6:]]
    try:
        alphas = _council.list_alphas()
    except Exception:
        alphas = []
    low = cand.lower()
    for a in alphas:
        if str(a.get("handle") or "").strip().lower() == low or str(a.get("name") or "").strip().lower() == low:
            return str(a.get("name") or cand)
    if low == "system":
        return "System"
    if "/task-" in raw:
        base = raw.split("/task-", 1)[0]
        for key in (base, f"antigravity:{base}", f"harness:{base}"):
            if key in nmap and nmap[key]:
                return f"{nmap[key]} Task"
        return "Background Task"
    return raw


def _detect_inter_agent_sender(text, name_map=None):
    """Return (sender_name, display_text, is_agent_msg) when text is an inter-agent or sub-agent wrapper."""
    raw = str(text or "")
    stripped = raw.strip()
    if not stripped:
        return None, raw, False

    m_tm = _TEAMMATE_MSG_RE.match(stripped)
    if m_tm:
        attrs, body = m_tm.group(1), m_tm.group(2).strip()
        m_attr = _ATTR_SENDER_RE.search(attrs or "")
        sender_raw = m_attr.group(1).strip() if m_attr else "Teammate"
        resolved = _resolve_agent_sender_label(sender_raw, name_map=name_map) or sender_raw
        return resolved, body or stripped, True

    m_msg = _HOST_MSG_RE.match(stripped)
    if m_msg:
        sender_raw = m_msg.group(1).strip()
        body = m_msg.group(2).strip()
        if body.startswith("[BROWSER_HOST_FACTS"):
            return "Browser Host", body, True
        resolved = _resolve_agent_sender_label(sender_raw, name_map=name_map) or sender_raw
        return resolved, body or stripped, True

    m_from = _FROM_HANDLE_RE.match(stripped)
    if m_from:
        tok = m_from.group(1) or m_from.group(2) or m_from.group(3)
        resolved = _resolve_agent_sender_label(tok, name_map=name_map) or tok.strip()
        return resolved, raw, True

    return None, raw, False


def _make_permission_denial_item(tool_name, tool_use_id, tool_input, message, timestamp, cwd=None, target="claude"):
    fix = _permissions.suggest_denial_fix(tool_name, tool_input, message=message, cwd=cwd)
    t_name = str(tool_name or fix.get("tool_name") or "").strip() or "Tool"
    msg_text = str(message or "").strip()
    if not msg_text:
        if fix.get("target_summary"):
            msg_text = "Permission required for %s (%s)" % (t_name, fix["target_summary"])
        else:
            msg_text = "Permission required for %s" % t_name
    clean_target = "agy" if str(target or "").strip().lower() == "agy" else "claude"
    return {
        "kind": "permission_denial",
        "target": clean_target,
        "tool_name": t_name,
        "tool_use_id": str(tool_use_id or ""),
        "target_summary": fix.get("target_summary") or "",
        "message": msg_text,
        "suggested_rule": fix.get("suggested_rule"),
        "suggested_directory": fix.get("suggested_directory"),
        "protected_blocked": bool(fix.get("protected_blocked")),
        "timestamp": timestamp,
    }


def _enrich_permission_denials(raw_items, cwd=None, transport=None):
    """Enrich permission_denial items with earlier tool_use inputs/cwd/target and drop duplicate denials."""
    tool_uses = {}
    seen_denial_ids = set()
    seen_turn_keys = set()
    session_target = "agy" if str(transport or "").strip().lower() == "agy_cli" else "claude"
    out = []
    for item in raw_items:
        kind = item.get("kind")
        if kind == "user":
            seen_turn_keys.clear()
            out.append(dict(item))
            continue
        if kind == "system_result":
            seen_turn_keys.clear()
            out.append(dict(item))
            continue
        if kind == "tool_use":
            tuid = str(item.get("tool_use_id") or "")
            if tuid:
                tool_uses[tuid] = (item.get("name") or "", item.get("input"))
            out.append(dict(item))
            continue
        if kind == "permission_denial":
            tuid = str(item.get("tool_use_id") or "")
            if tuid and tuid in seen_denial_ids:
                continue
            if tuid and tuid in tool_uses:
                tu_name, tu_input = tool_uses[tuid]
                enriched = _make_permission_denial_item(
                    tu_name or item.get("tool_name") or "",
                    tuid,
                    tu_input,
                    item.get("message") or "",
                    item.get("timestamp"),
                    cwd=cwd,
                    target=session_target,
                )
            else:
                enriched = dict(item)
                enriched["target"] = session_target
                if cwd and enriched.get("suggested_directory"):
                    try:
                        if _permissions._is_within_dir(pathlib.Path(enriched["suggested_directory"]), cwd):
                            enriched["suggested_directory"] = None
                    except OSError:
                        pass
            turn_key = (
                str(enriched.get("tool_name") or "").strip().lower(),
                str(enriched.get("target_summary") or "").strip().lower(),
            )
            if not tuid and turn_key[1] and turn_key in seen_turn_keys:
                continue
            out.append(enriched)
            if tuid:
                seen_denial_ids.add(tuid)
            if turn_key[1]:
                seen_turn_keys.add(turn_key)
            continue
        out.append(dict(item))
    return out


def _normalize_harness_event(obj):
    """Convert one stream-json event (or harness_* line) into uniform items."""
    items = []
    kind = obj.get("type")
    ts = obj.get("timestamp")
    if kind == "harness_user":
        sender_raw = _coerce_text(obj.get("sender")).strip()
        if sender_raw == "user":
            items.append({"kind": "user", "sender": "You", "sender_type": "user",
                          "explicit_human": True, "text": _coerce_text(obj.get("text")), "timestamp": ts})
        elif sender_raw == "beta_callback":
            items.append({"kind": "user", "sender": "Beta Callback", "sender_type": "beta_callback",
                          "explicit_human": False, "text": _coerce_text(obj.get("text")), "timestamp": ts})
        else:
            is_generic = sender_raw.lower() in ("", "orchestrator", "alpha")
            label = "Alpha" if is_generic else (_resolve_agent_sender_label(sender_raw) or sender_raw)
            items.append({"kind": "user", "sender": label, "sender_type": "agent",
                          "text": _coerce_text(obj.get("text")), "timestamp": ts})
    elif kind == "harness_stderr":
        items.append({"kind": "stderr", "text": _coerce_text(obj.get("text")), "timestamp": ts})
    elif kind == "harness_compaction":
        prev_tok = obj.get("prev_tokens")
        if prev_tok is None:
            prev_tok = obj.get("prev_context_tokens")
        prev_win = obj.get("prev_window")
        if prev_win is None:
            prev_win = obj.get("context_window_tokens")
        items.append({
            "kind": "compaction",
            "timestamp": ts,
            "trigger": str(obj.get("trigger") or "manual"),
            "prev_context_pct": obj.get("prev_context_pct"),
            "prev_tokens": prev_tok,
            "prev_window": prev_win,
            "prev_session_id": obj.get("prev_session_id"),
            "compaction_count": obj.get("compaction_count"),
            "summary": _coerce_text(obj.get("summary")),
        })
    elif kind == "harness_rotation":
        items.append({
            "kind": "rotation",
            "timestamp": ts,
            "direction": str(obj.get("direction") or ""),
            "from_id": obj.get("from_id"),
            "to_id": obj.get("to_id"),
            "shift_number": obj.get("shift_number"),
            "reason": str(obj.get("reason") or ""),
            "reason_text": _coerce_text(obj.get("reason_text")),
            "archived_children_count": int(obj.get("archived_children_count") or 0),
            "summary": _coerce_text(obj.get("summary")),
        })
    elif kind == "assistant" and isinstance(obj.get("message"), dict):
        for block in obj["message"].get("content") or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and block.get("text"):
                items.append({"kind": "assistant", "text": _coerce_text(block["text"]),
                              "model": obj["message"].get("model"), "timestamp": ts})
            elif btype == "thinking" and block.get("thinking"):
                items.append({"kind": "thinking", "text": _coerce_text(block["thinking"]), "timestamp": ts})
            elif btype == "tool_use":
                tool_input = block.get("input")
                tool_name = block.get("name")
                skill_name = _detect_skill_invocation(tool_name, tool_input)
                item = {"kind": "tool_use", "tool_use_id": block.get("id"),
                        "name": tool_name, "input": tool_input,
                        "summary": ("Skill %s" % skill_name) if skill_name else _tool_summary(tool_name, tool_input),
                        "timestamp": ts}
                if skill_name:
                    item["skill_name"] = skill_name
                items.append(item)
    elif kind == "user" and isinstance(obj.get("message"), dict):
        for block in obj["message"].get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                text_content = _result_text(block.get("content"))
                is_err = bool(block.get("is_error"))
                tuid = block.get("tool_use_id")
                items.append({"kind": "tool_result", "tool_use_id": tuid,
                              "content": text_content,
                              "is_error": is_err, "timestamp": ts})
                if is_err and _permissions.is_permission_denial_text(text_content):
                    items.append(_make_permission_denial_item(
                        block.get("tool_name") or "", tuid, block.get("tool_input"), text_content, ts
                    ))
    elif kind == "result":
        denials = obj.get("permission_denials")
        if isinstance(denials, list):
            for entry in denials:
                if not isinstance(entry, dict):
                    continue
                d_tool = entry.get("tool_name") or entry.get("tool") or entry.get("name") or ""
                d_id = entry.get("tool_use_id") or entry.get("id") or ""
                d_input = entry.get("tool_input") if isinstance(entry.get("tool_input"), dict) else (
                    entry.get("input") if isinstance(entry.get("input"), dict) else None
                )
                d_msg = _coerce_text(entry.get("message") or entry.get("reason") or entry.get("error") or "")
                items.append(_make_permission_denial_item(d_tool, d_id, d_input, d_msg, ts))
        items.append({"kind": "system_result", "duration_ms": obj.get("duration_ms"),
                      "num_turns": obj.get("num_turns"), "cost_usd": obj.get("total_cost_usd"),
                      "usage": obj.get("usage"), "is_error": bool(obj.get("is_error")),
                      "text": _coerce_text(obj.get("result")) if obj.get("is_error") else None,
                      "timestamp": ts})
    return items


def _normalize_claude_line(obj):
    """Convert one native transcript line into uniform items."""
    items = []
    kind = obj.get("type")
    ts = obj.get("timestamp")
    if kind == "system" and obj.get("subtype") == "compact_boundary":
        items.append({
            "kind": "compaction",
            "timestamp": ts,
            "trigger": "native",
            "prev_context_pct": None,
            "prev_tokens": None,
            "prev_window": None,
            "prev_session_id": obj.get("sessionId") or obj.get("session_id"),
            "compaction_count": None,
            "summary": _coerce_text(obj.get("content") or "Claude Code compacted conversation context in place."),
        })
        return items
    message = obj.get("message")
    if not isinstance(message, dict):
        return items
    content = message.get("content")
    if kind == "user":
        text = _user_text_of(message).strip()
        has_tool_results = isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
        det_sender, det_text, is_inter = _detect_inter_agent_sender(text) if text else (None, text, False)
        is_noise = obj.get("isMeta") or obj.get("isCompactSummary") or (text.startswith("<") and not has_tool_results and not is_inter)
        if text and not is_noise and not has_tool_results:
            if is_inter and det_sender:
                items.append({"kind": "user", "sender": det_sender, "sender_type": "agent", "text": det_text, "timestamp": ts})
            else:
                items.append({"kind": "user", "sender": "You", "text": text, "timestamp": ts})
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    text_content = _result_text(block.get("content"))
                    is_err = bool(block.get("is_error"))
                    tuid = block.get("tool_use_id")
                    items.append({"kind": "tool_result", "tool_use_id": tuid,
                                  "content": text_content,
                                  "is_error": is_err, "timestamp": ts})
                    if is_err and _permissions.is_permission_denial_text(text_content):
                        items.append(_make_permission_denial_item(
                            block.get("tool_name") or "", tuid, block.get("tool_input"), text_content, ts
                        ))
    elif kind == "assistant":
        for block in content or []:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "text" and block.get("text"):
                items.append({"kind": "assistant", "text": block["text"],
                              "model": message.get("model"), "timestamp": ts})
            elif btype == "thinking" and block.get("thinking"):
                items.append({"kind": "thinking", "text": block["thinking"], "timestamp": ts})
            elif btype == "tool_use":
                tool_input = block.get("input")
                tool_name = block.get("name")
                skill_name = _detect_skill_invocation(tool_name, tool_input)
                item = {"kind": "tool_use", "tool_use_id": block.get("id"),
                        "name": tool_name, "input": tool_input,
                        "summary": ("Skill %s" % skill_name) if skill_name else _tool_summary(tool_name, tool_input),
                        "timestamp": ts}
                if skill_name:
                    item["skill_name"] = skill_name
                items.append(item)
    return items


def _resolve_parent_sender_name(meta, name_map):
    for cand in (meta.get("parent_id"), meta.get("parent_session_id")):
        if not cand:
            continue
        c_str = str(cand).strip()
        for key in (c_str, c_str[6:] if c_str.startswith("local_") else None):
            if key and key in name_map and name_map[key]:
                return name_map[key]
    raw_sender = str(meta.get("sender") or "").strip()
    if raw_sender and raw_sender.lower() not in ("user", "orchestrator", "alpha"):
        return _resolve_agent_sender_label(raw_sender, name_map=name_map) or raw_sender
    if meta.get("is_subagent") or meta.get("parent_session_id") or meta.get("parent_id"):
        return "Parent Agent"
    return None


_SESSION_ITEMS_CACHE_LOCK = threading.Lock()
_SESSION_ITEMS_CACHE = collections.OrderedDict()
_SESSION_ITEMS_CACHE_MAX = 24


def _load_harness_items_cached(events_path):
    """Return normalized harness items from an incremental byte-offset LRU cache."""
    try:
        stat = events_path.stat()
    except OSError:
        return []
    path_key = str(events_path)
    mtime_ns = stat.st_mtime_ns
    size = stat.st_size
    with _SESSION_ITEMS_CACHE_LOCK:
        entry = _SESSION_ITEMS_CACHE.get(path_key)
        if entry is not None and entry["mtime_ns"] == mtime_ns and entry["size"] == size:
            _SESSION_ITEMS_CACHE.move_to_end(path_key)
            return list(entry["items"])
        if entry is not None and size >= entry["offset"] and size > entry["size"] and entry["offset"] > 0:
            base_items = list(entry["items"])
            start_offset = entry["offset"]
        else:
            base_items = []
            start_offset = 0
    try:
        with events_path.open("rb") as handle:
            if start_offset > 0:
                handle.seek(start_offset)
            chunk = handle.read()
    except OSError:
        return []
    last_nl = chunk.rfind(b"\n")
    if last_nl >= 0:
        complete_bytes = chunk[:last_nl + 1]
        trailing_bytes = chunk[last_nl + 1:]
        for obj in _iter_json_lines(complete_bytes):
            base_items.extend(_normalize_harness_event(obj))
        new_offset = start_offset + last_nl + 1
    else:
        trailing_bytes = chunk
        new_offset = start_offset
    if trailing_bytes.strip():
        result_items = list(base_items)
        for obj in _iter_json_lines(trailing_bytes):
            result_items.extend(_normalize_harness_event(obj))
    else:
        result_items = base_items
    with _SESSION_ITEMS_CACHE_LOCK:
        _SESSION_ITEMS_CACHE[path_key] = {
            "mtime_ns": mtime_ns,
            "size": size,
            "offset": new_offset,
            "items": base_items,
        }
        _SESSION_ITEMS_CACHE.move_to_end(path_key)
        while len(_SESSION_ITEMS_CACHE) > _SESSION_ITEMS_CACHE_MAX:
            _SESSION_ITEMS_CACHE.popitem(last=False)
    return list(result_items)


def _session_items(source, key, after):
    """Return (meta, items[after:], total) for a session."""
    if not _SESSION_NAME_MAP:
        try:
            _list_sessions()
        except Exception:
            pass
    if source == "harness":
        meta_path, events_path = _find_harness_files(key)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise LookupError("run not found")
        if not isinstance(meta, dict):
            raise LookupError("run not found")
        meta = _enrich_harness_entry(meta, key)
        raw_items = _load_harness_items_cached(events_path)
    elif source == "antigravity":
        meta, raw_items, _ag_total = _agy_store.read_antigravity_items(key, after=0)
    else:
        path = _resolve_claude_path(key)
        meta = _scan_claude_file(path)
        if meta is None:
            raise LookupError("session not found")
        raw_items, skipped = _load_claude_items(path)
        if skipped:
            meta["skipped_items"] = skipped

    items = _enrich_permission_denials(raw_items, cwd=meta.get("cwd"), transport=meta.get("transport"))
    total = len(items)
    try:
        after = int(after)
    except (TypeError, ValueError):
        after = 0
    if after < 0:
        after = 0
    _attach_git_pr(meta)
    cfg = _read_wolfeden_config()
    custom_titles = _clean_custom_titles(cfg.get("custom_titles"))
    status_previews = _clean_status_previews(cfg.get("status_previews"))
    meta["auto_title"] = meta.get("display_title") or ""
    override = custom_titles.get(meta.get("id"))
    if override:
        meta["display_title"] = override
        meta["is_renamed"] = True
    preview_entry = _resolve_preview_for_session(meta, status_previews)
    if preview_entry:
        meta["status_preview"] = preview_entry["text"]
        meta["status_preview_kind"] = preview_entry["kind"]
        meta["status_preview_updated_at"] = preview_entry["updated_at"]
        meta["status_preview_is_fallback"] = False
    elif meta.get("blocker_summary"):
        meta["status_preview"] = meta["blocker_summary"]
        meta["status_preview_kind"] = "blocked"
        meta["status_preview_updated_at"] = meta.get("updated_at")
        meta["status_preview_is_fallback"] = True
    else:
        fallback_snippet = str(meta.get("last_assistant_snippet") or "").strip()
        if not fallback_snippet:
            for it in reversed(items):
                if it.get("kind") == "assistant" and isinstance(it.get("text"), str) and it["text"].strip():
                    fallback_snippet = _extract_assistant_snippet(it["text"])
                    if fallback_snippet:
                        break
        if fallback_snippet:
            meta["status_preview"] = fallback_snippet
            meta["status_preview_kind"] = "snippet"
            meta["status_preview_updated_at"] = meta.get("updated_at")
            meta["status_preview_is_fallback"] = True
        else:
            meta["status_preview"] = ""
            meta["status_preview_kind"] = ""
            meta["status_preview_updated_at"] = None
            meta["status_preview_is_fallback"] = False
    sg = _compute_spend_guard(cfg=cfg)
    if not meta.get("provider_id"):
        meta["provider_id"] = _provider_for_session(meta)
    meta["uses_claude_credits"] = bool(
        meta.get("has_fallback_credit")
        or (
            meta.get("uses_claude_model")
            and (meta.get("status") == "running" or bool(os.environ.get("ANTHROPIC_API_KEY")) or sg.get("limit_reached") or sg.get("effective_low_spend"))
        )
    )
    if not meta.get("billing_source"):
        b_src, b_lbl = _session_billing_info(meta)
        meta["billing_source"] = b_src
        meta["billing_label"] = b_lbl
    _attach_plan_quota_stats(meta, sg=sg, cfg=cfg)

    parent_agent_name = _resolve_parent_sender_name(meta, _SESSION_NAME_MAP)
    meta["parent_name"] = parent_agent_name
    st_meta = meta.get("stats") or {}
    c_mode = st_meta.get("cost_mode") or "api"
    wk_limit = float(st_meta.get("weekly_limit_usd") or 0.0)
    pricing_model = meta.get("actual_model") if meta.get("model_mismatch") else meta.get("model")
    pricing_resolved = meta.get("actual_model") if meta.get("model_mismatch") else meta.get("resolved_model")
    is_child_agent = bool(
        meta.get("is_subagent")
        or meta.get("parent_id")
        or meta.get("parent_session_id")
        or (str(meta.get("sender") or "").lower() not in ("", "user"))
    )

    for it in items:
        ikind = it.get("kind")
        if ikind == "user":
            explicit_human = bool(it.pop("explicit_human", False))
            det_sender, det_text, is_inter = _detect_inter_agent_sender(it.get("text") or "", _SESSION_NAME_MAP)
            if is_inter and det_sender:
                it["sender"] = det_sender
                it["sender_type"] = "agent"
                it["text"] = det_text
            elif is_child_agent and not explicit_human and it.get("sender") in (None, "", "You"):
                it["sender"] = parent_agent_name or "Parent Agent"
                it["sender_type"] = "agent"
            elif it.get("sender_type") == "agent" and it.get("sender") in ("Alpha", "Alpha (Wolfe)", "orchestrator") and parent_agent_name:
                it["sender"] = parent_agent_name
            else:
                it.setdefault("sender_type", "user" if it.get("sender") in (None, "", "You") else "agent")
        elif ikind == "system_result":
            u_turn = it.get("usage")
            if isinstance(u_turn, dict) and any(
                int(u_turn.get(k) or 0) > 0
                for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
            ):
                turn_cost = float(_compute_usage_stats(pricing_model, pricing_resolved, u_turn).get("est_cost_usd") or 0.0)
            elif c_mode == "local":
                turn_cost = 0.0
            else:
                try:
                    turn_cost = float(it.get("cost_usd") or 0.0)
                except (TypeError, ValueError):
                    turn_cost = 0.0
            it["cost_usd"] = round(turn_cost, 4)
            it["cost_mode"] = c_mode
            it["billing_label"] = meta.get("billing_label") or ""
            it["plan_platform"] = st_meta.get("plan_platform")
            if c_mode == "plan" and wk_limit > 0:
                it["weekly_limit_pct"] = round((turn_cost / wk_limit) * 100.0, 2)

    canonical_sid = str(meta.get("id") or "").strip()
    pending_approvals = _APPROVALS.list_for_session(canonical_sid) if canonical_sid else []
    meta["pending_approvals"] = pending_approvals
    meta["pending_approval_count"] = len(pending_approvals)

    return meta, items[after:], total


MAX_PARSE_BYTES = 6291456
_items_cache = {}


def _load_claude_items(path):
    """Return (items, skipped) for a native transcript."""
    try:
        stat = path.stat()
    except OSError:
        raise LookupError("session not found")
    cache_key = (stat.st_mtime, stat.st_size)
    cached = _items_cache.get(str(path))
    if cached and cached[0] == cache_key:
        return cached[1], cached[2]
    size = stat.st_size
    skipped = 0
    if size <= MAX_PARSE_BYTES:
        head = path.read_bytes()
        tail = b""
    else:
        head_bytes = MAX_PARSE_BYTES // 2
        tail_bytes = MAX_PARSE_BYTES - head_bytes
        with path.open("rb") as handle:
            head = handle.read(head_bytes)
            head_end = handle.tell()
            handle.seek(size - tail_bytes)
            tail = handle.read(tail_bytes)
        if b"\n" in tail:
            tail = tail.split(b"\n", 1)[1]
        skipped = _count_lines_between(path, head_end, size - tail_bytes)
    items = []
    for obj in _iter_json_lines(head):
        items.extend(_normalize_claude_line(obj))
    for obj in _iter_json_lines(tail):
        items.extend(_normalize_claude_line(obj))
    _items_cache[str(path)] = (cache_key, items, skipped)
    return items, skipped


def _run_git(cwd, args, timeout=4.0):
    try:
        return subprocess.run(
            ["git", "-C", str(cwd)] + list(args),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=(getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _session_git_diff(source, key):
    meta, _, _ = _session_items(source, key, 10 ** 9)
    cwd_raw = (meta.get("cwd") or "").strip()
    if not cwd_raw or not pathlib.Path(cwd_raw).is_dir():
        return {"is_repo": False, "root": "", "branch": "", "files": [], "diff": "", "truncated": False, "clean": True}

    top = _run_git(cwd_raw, ["rev-parse", "--show-toplevel"])
    if top is None or top.returncode != 0:
        return {"is_repo": False, "root": "", "branch": "", "files": [], "diff": "", "truncated": False, "clean": True}
    root = (top.stdout or "").strip() or cwd_raw

    br_res = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = (br_res.stdout or "").strip() if br_res and br_res.returncode == 0 else ""

    st_res = _run_git(root, ["status", "--short", "--untracked-files=all"])
    files = []
    if st_res and st_res.returncode == 0:
        for line in (st_res.stdout or "").splitlines():
            if len(line) < 4:
                continue
            status_code = line[:2].strip() or "?"
            rel_path = line[3:].strip().strip('"')
            if " -> " in rel_path:
                rel_path = rel_path.split(" -> ", 1)[1].strip().strip('"')
            if pathlib.Path(rel_path).name.lower().startswith(".env"):
                continue
            files.append({"status": status_code, "path": rel_path})

    pathspecs = ["--", ".", ":(exclude).env", ":(exclude).env.*", ":(exclude)*.env"]
    diff_res = _run_git(root, ["diff", "HEAD", "--no-color"] + pathspecs, timeout=5.0)
    if diff_res is None or diff_res.returncode != 0:
        diff_res = _run_git(root, ["diff", "--no-color"] + pathspecs, timeout=5.0)
    diff_text = diff_res.stdout if (diff_res and diff_res.returncode == 0 and diff_res.stdout) else ""
    truncated = False
    if len(diff_text.encode("utf-8", "replace")) > MAX_DIFF_BYTES:
        diff_text = diff_text.encode("utf-8", "replace")[:MAX_DIFF_BYTES].decode("utf-8", "replace")
        diff_text += "\n\n... diff truncated at 120 KB ..."
        truncated = True
    return {
        "is_repo": True,
        "root": root,
        "branch": branch,
        "files": files,
        "diff": diff_text,
        "truncated": truncated,
        "clean": len(files) == 0 and not diff_text.strip(),
    }


def _detect_image_magic(raw):
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return None, None


def _save_image_upload(payload):
    raw_b64 = payload.get("data_url") or payload.get("data_base64") or ""
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        raise ValueError("missing image payload")
    s = raw_b64.strip()
    if s.lower().startswith("data:") and "," in s:
        s = s.split(",", 1)[1]
    try:
        raw = base64.b64decode(s, validate=True)
    except Exception as exc:
        raise ValueError("invalid base64 image data: %s" % exc)
    if not raw:
        raise ValueError("empty image payload")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError("image exceeds 8 MB limit")
    ext, mime = _detect_image_magic(raw)
    if not ext:
        raise ValueError("unsupported image format; use PNG, JPEG, WebP, or GIF")
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    orig_stem = re.sub(r"[^A-Za-z0-9_-]+", "-", pathlib.Path(str(payload.get("filename") or "clip")).stem).strip("-")[:24] or "clip"
    stamp = _utcnow().strftime("%Y%m%d-%H%M%S")
    dest = UPLOADS_DIR / ("%s-%s-%s%s" % (orig_stem, stamp, uuid.uuid4().hex[:6], ext))
    dest.write_bytes(raw)
    return {
        "ok": True,
        "path": str(dest),
        "filename": dest.name,
        "size": len(raw),
        "mime": mime,
    }


def _read_tasks_unlocked():
    if not WOLFEDEN_TASKS_PATH.is_file():
        return []
    try:
        data = json.loads(WOLFEDEN_TASKS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    raw_tasks = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(raw_tasks, list):
        return []
    return [t for t in raw_tasks if isinstance(t, dict) and isinstance(t.get("id"), str) and t.get("id")]


def _write_tasks_unlocked(tasks):
    WOLFEDEN_TASKS_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "tasks": tasks}
    WOLFEDEN_TASKS_PATH.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def _sweep_done_tasks(tasks, now=None):
    """Archive any active task that has been in 'done' for >= 24 hours."""
    ref_now = now or _utcnow()
    changed = False
    for t in tasks:
        if t.get("archived") or t.get("status") != "done":
            continue
        dt = _parse_ts(t.get("done_at")) or _parse_ts(t.get("updated_at"))
        if dt is None:
            t["done_at"] = _iso(ref_now)
            changed = True
            continue
        if (ref_now - dt).total_seconds() >= DONE_ARCHIVE_AFTER_SECONDS:
            t["archived"] = True
            t["archived_at"] = _iso(ref_now)
            changed = True
    return changed


def _tasks_response_unlocked(tasks, extra=None):
    epoch = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)
    ordered = sorted(tasks, key=lambda t: _parse_ts(t.get("updated_at")) or epoch, reverse=True)
    res = {
        "tasks": ordered,
        "active_count": sum(1 for t in ordered if not t.get("archived")),
        "archived_count": sum(1 for t in ordered if t.get("archived")),
    }
    if extra:
        res.update(extra)
    return res


def _clean_task_str(val, max_len, single_line=True):
    if not isinstance(val, str):
        return ""
    s = " ".join(val.split()).strip() if single_line else val.strip()
    return s[:max_len]


def _clean_pr_url(val):
    s = _clean_task_str(val, 300, single_line=True)
    if not s:
        return ""
    if not (s.startswith("https://") or s.startswith("http://")):
        raise ValueError("pr_url must start with http:// or https://")
    return s


def _list_tasks():
    with _TASKS_LOCK:
        tasks = _read_tasks_unlocked()
        if _sweep_done_tasks(tasks):
            try:
                _write_tasks_unlocked(tasks)
            except OSError:
                pass
        return _tasks_response_unlocked(tasks)


def _create_task(payload):
    title = _clean_task_str(payload.get("title"), 140)
    if not title:
        raise ValueError("title is required")
    status = str(payload.get("status") or "queued").strip().lower()
    if status not in TASK_STATUSES:
        raise ValueError("invalid task status")
    priority = str(payload.get("priority") or "medium").strip().lower()
    if priority not in TASK_PRIORITIES:
        raise ValueError("invalid task priority")
    pr_url = _clean_pr_url(payload.get("pr_url") or "")
    raw_pr_num = payload.get("pr_number")
    pr_number = None
    if raw_pr_num is not None and raw_pr_num != "":
        try:
            pr_number = int(raw_pr_num)
        except (TypeError, ValueError):
            raise ValueError("pr_number must be an integer")
    elif pr_url:
        m_num = re.search(r"/pull/(\d+)\b", pr_url)
        if m_num:
            pr_number = int(m_num.group(1))
    now_iso = _iso(_utcnow())
    task = {
        "id": "task-" + uuid.uuid4().hex[:10],
        "title": title,
        "description": _clean_task_str(payload.get("description") or "", 2000, single_line=False),
        "status": status,
        "priority": priority,
        "owner": _clean_task_str(payload.get("owner") or "", 60),
        "thread_id": _clean_task_str(payload.get("thread_id") or "", 240),
        "pr_url": pr_url,
        "pr_number": pr_number,
        "source": "manual",
        "created_at": now_iso,
        "updated_at": now_iso,
        "done_at": now_iso if status == "done" else None,
        "archived": False,
        "archived_at": None,
    }
    with _TASKS_LOCK:
        tasks = _read_tasks_unlocked()
        _sweep_done_tasks(tasks)
        tasks.append(task)
        _write_tasks_unlocked(tasks)
    return task


def _update_task(task_id, payload):
    tid = str(task_id or "").strip()
    if not tid:
        raise LookupError("task not found")
    now_iso = _iso(_utcnow())
    with _TASKS_LOCK:
        tasks = _read_tasks_unlocked()
        target = next((t for t in tasks if t.get("id") == tid), None)
        if target is None:
            raise LookupError("task not found")
        if "title" in payload:
            t_val = _clean_task_str(payload.get("title"), 140)
            if not t_val:
                raise ValueError("title cannot be empty")
            target["title"] = t_val
        if "description" in payload:
            target["description"] = _clean_task_str(payload.get("description") or "", 2000, single_line=False)
        if "priority" in payload:
            prio = str(payload.get("priority") or "").strip().lower()
            if prio not in TASK_PRIORITIES:
                raise ValueError("invalid task priority")
            target["priority"] = prio
        if "owner" in payload:
            target["owner"] = _clean_task_str(payload.get("owner") or "", 60)
        if "thread_id" in payload:
            target["thread_id"] = _clean_task_str(payload.get("thread_id") or "", 240)
        if "pr_url" in payload:
            pr_url = _clean_pr_url(payload.get("pr_url") or "")
            target["pr_url"] = pr_url
            m_num = re.search(r"/pull/(\d+)\b", pr_url) if pr_url else None
            if "pr_number" not in payload:
                target["pr_number"] = int(m_num.group(1)) if m_num else None
        if "pr_number" in payload:
            raw_num = payload.get("pr_number")
            target["pr_number"] = int(raw_num) if raw_num not in (None, "") else None
        if "status" in payload:
            new_st = str(payload.get("status") or "").strip().lower()
            if new_st not in TASK_STATUSES:
                raise ValueError("invalid task status")
            old_st = target.get("status")
            target["status"] = new_st
            if new_st == "done":
                if old_st != "done" or target.get("archived"):
                    target["done_at"] = now_iso
                target["archived"] = False
                target["archived_at"] = None
            else:
                target["done_at"] = None
                if old_st == "done" and "archived" not in payload:
                    target["archived"] = False
                    target["archived_at"] = None
        if "archived" in payload:
            arch = bool(payload.get("archived"))
            target["archived"] = arch
            if arch:
                target["archived_at"] = now_iso
            else:
                target["archived_at"] = None
                if target.get("status") == "done":
                    target["done_at"] = now_iso
        target["updated_at"] = now_iso
        _sweep_done_tasks(tasks)
        _write_tasks_unlocked(tasks)
        return dict(target)


def _delete_task(task_id):
    tid = str(task_id or "").strip()
    with _TASKS_LOCK:
        tasks = _read_tasks_unlocked()
        kept = [t for t in tasks if t.get("id") != tid]
        if len(kept) == len(tasks):
            raise LookupError("task not found")
        _write_tasks_unlocked(kept)


def _map_pr_to_task_status(pr):
    state = str(pr.get("state") or "").upper()
    if state == "MERGED":
        return "done"
    labels = [str(x).lower() for x in (pr.get("labels") or [])]
    if any("blocked" in lbl or "waiting" in lbl for lbl in labels) or pr.get("ci") == "fail":
        return "blocked"
    if any("ready" in lbl for lbl in labels) or (not pr.get("is_draft") and pr.get("ci") == "pass"):
        return "ready"
    return "in_progress"


def _sync_tasks_from_prs():
    now_dt = _utcnow()
    now_iso = _iso(now_dt)
    prs = _collect_all_cached_prs(_get_default_cwd())
    sessions = _list_sessions()
    sess_by_branch = {}
    for s in sessions:
        br = s.get("git_branch")
        if br and br not in sess_by_branch:
            sess_by_branch[br] = s

    synced = 0
    with _TASKS_LOCK:
        tasks = _read_tasks_unlocked()
        by_pr_url = {t.get("pr_url"): t for t in tasks if t.get("pr_url")}
        for pr in prs:
            pr_url = pr.get("url") or ""
            pr_state = str(pr.get("state") or "").upper()
            if not pr_url or pr_state == "CLOSED":
                continue
            status = _map_pr_to_task_status(pr)
            head_ref = pr.get("head_ref") or ""
            matched = sess_by_branch.get(head_ref)
            done_ts_str = pr.get("merged_at") or pr.get("updated_at") or now_iso
            done_dt = _parse_ts(done_ts_str) or now_dt
            too_old_merged = status == "done" and (now_dt - done_dt).total_seconds() >= DONE_ARCHIVE_AFTER_SECONDS

            existing = by_pr_url.get(pr_url)
            if existing is None:
                if too_old_merged:
                    continue
                task = {
                    "id": "task-" + uuid.uuid4().hex[:10],
                    "title": _clean_task_str(pr.get("title") or ("PR #%s" % pr.get("number")), 140),
                    "description": ("Branch: " + head_ref) if head_ref else "",
                    "status": status,
                    "priority": "high" if status == "blocked" else "medium",
                    "owner": _clean_task_str((matched or {}).get("display_title") or "", 60),
                    "thread_id": _clean_task_str((matched or {}).get("id") or "", 240),
                    "pr_url": pr_url,
                    "pr_number": pr.get("number"),
                    "source": "pr",
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "done_at": done_ts_str if status == "done" else None,
                    "archived": False,
                    "archived_at": None,
                }
                tasks.append(task)
                by_pr_url[pr_url] = task
                synced += 1
            else:
                changed = False
                if existing.get("status") != status:
                    existing["status"] = status
                    if status == "done":
                        existing["done_at"] = done_ts_str
                        existing["archived"] = bool(too_old_merged)
                        existing["archived_at"] = now_iso if too_old_merged else None
                    else:
                        existing["done_at"] = None
                        existing["archived"] = False
                        existing["archived_at"] = None
                    changed = True
                if matched and not existing.get("thread_id"):
                    existing["thread_id"] = matched.get("id") or ""
                    if not existing.get("owner"):
                        existing["owner"] = _clean_task_str(matched.get("display_title") or "", 60)
                    changed = True
                if changed:
                    existing["updated_at"] = now_iso
                    synced += 1

        _sweep_done_tasks(tasks, now=now_dt)
        _write_tasks_unlocked(tasks)
        return _tasks_response_unlocked(tasks, {"synced_count": synced})


def _count_lines_between(path, start, end):
    span = end - start
    if span <= 0:
        return 0
    count = 0
    remaining = span
    with path.open("rb") as handle:
        handle.seek(start)
        while remaining > 0:
            chunk = handle.read(min(1048576, remaining))
            if not chunk:
                break
            count += chunk.count(b"\n")
            remaining -= len(chunk)
    return count


# --- process spawning -----------------------------------------------------------------


def _detached_flags():
    if os.name != "nt":
        return 0
    # Never combine DETACHED_PROCESS and CREATE_NO_WINDOW on Windows: doing so
    # breaks consoleless PowerShell subprocesses so they exit 0 immediately.
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        return CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    return CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS


def _spawn_detached(args, cwd=None, env=None):
    kwargs = {
        "cwd": str(cwd) if cwd else None,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "env": env,
    }
    if os.name == "nt":
        kwargs["creationflags"] = _detached_flags()
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen([str(a) for a in args], **kwargs)


def _new_run_id():
    stamp = _utcnow().strftime("%Y%m%d-%H%M%S")
    return "%s-%s" % (stamp, uuid.uuid4().hex[:6])


def _build_continuity_prompt(source, key, new_message, max_turns=8):
    """Build a compact transcript recap when migrating an existing thread to a fresh CLI conversation."""
    recent_ctx = []
    try:
        items = _session_items(source, key, 0)[1]
    except Exception:
        items = []
    for it in items[-max_turns:]:
        if it.get("kind") in ("user", "assistant") and it.get("text"):
            txt_it = str(it["text"]).strip()
            if txt_it.startswith("Previous turns for continuity:"):
                continue
            recent_ctx.append("%s: %s" % (it["kind"].upper(), _clip(txt_it, 600)))
    if recent_ctx and not str(new_message or "").startswith("Previous turns for continuity:"):
        return "Previous turns for continuity:\n" + "\n".join(recent_ctx) + "\n\nNew message:\n" + str(new_message or "")
    return str(new_message or "")


_AGY_TOOL_INPUT_CAP = 4000    # chars per tool-input string kept in events.jsonl (e.g. a whole file being written)
_AGY_TOOL_OUTPUT_CAP = 16000  # chars of tool output / error kept per result


def _spawn_agy_run_thread(
    run_id,
    model,
    cwd,
    prompt_text,
    effort="",
    permission_mode="acceptEdits",
    meta_updates=None,
    display_text=None,
    existing_conversation_id=None,
    fallback_prompt_text=None,
    sender="user",
):
    """Run a native Antigravity (`agy -p --output-format stream-json`) turn and write WolfeDen events.jsonl."""
    agy_bin = _providers._find_agy_bin()
    if not agy_bin:
        raise OSError("agy CLI is not installed")
    prompt_text = _strip_nul_bytes(prompt_text)
    if fallback_prompt_text is not None:
        fallback_prompt_text = _strip_nul_bytes(fallback_prompt_text)
    if display_text is not None:
        display_text = _strip_nul_bytes(display_text)
    meta_path = RUNS_DIR / ("%s.meta.json" % run_id)
    events_path = RUNS_DIR / ("%s.events.jsonl" % run_id)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    now = _iso(_utcnow())
    agy_model = _providers.resolve_agy_model(model, effort=effort)
    agy_mode = "plan" if permission_mode == "plan" else ("auto" if permission_mode in ("auto", "dontAsk") else "accept-edits")
    agy_add_dirs = _permissions.get_effective_additional_dirs(cwd=cwd)

    with events_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({
            "type": "harness_user",
            "timestamp": now,
            "sender": sender,
            "text": display_text if display_text is not None else prompt_text,
        }, ensure_ascii=False) + "\n")

    def _build_cmd(p_text, conv_arg):
        c = [
            agy_bin,
            "-p",
            _strip_nul_bytes(p_text),
            "--model",
            agy_model,
            "--mode",
            agy_mode,
            "--output-format",
            "stream-json",
        ]
        for extra_dir in agy_add_dirs:
            c += ["--add-dir", extra_dir]
        if permission_mode not in ("plan", "manual"):
            c.append("--dangerously-skip-permissions")
        if _providers.is_valid_uuid(conv_arg):
            c += ["--conversation", str(conv_arg).strip()]
        return c

    def _popen(cmd_args):
        kw = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "cwd": cwd,
            "bufsize": 1,
            "encoding": "utf-8",
            "errors": "replace",
            "env": _thread_env("harness:%s" % run_id),
        }
        if os.name == "nt":
            kw["creationflags"] = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        else:
            kw["start_new_session"] = True
        return subprocess.Popen(cmd_args, **kw)

    first_conv = str(existing_conversation_id).strip() if _providers.is_valid_uuid(existing_conversation_id) else None
    turn_t0 = time.monotonic()
    proc = _popen(_build_cmd(prompt_text, first_conv))

    def _write_meta(updates):
        try:
            _update_harness_meta_atomic(meta_path, updates, run_id=run_id)
        except OSError:
            pass

    init_meta = {}
    if isinstance(meta_updates, dict):
        for k, v in meta_updates.items():
            if k not in ("billing_source", "billing_label", "actual_model", "resolved_model", "agy_conversation_id"):
                init_meta[k] = v
    # Applied after the seed (which carries "pid": None) so the run is seen as live, not "stopped".
    init_meta.update({
        "status": "running",
        "pid": proc.pid,
        "transport": "agy_cli",
        "updated_at": now,
        "finished_at": None,
        # Clear stale turn-end evidence so a follow-up turn is never read as a ghost.
        "exit_code": None,
        # A follow-up turn must not show the previous turn's duration while running.
        "turn_started_at": now,
        "duration_s": None,
    })
    _write_meta(init_meta)

    def _append_evt(obj):
        try:
            with events_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(obj, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def _translate_usage(u):
        if not isinstance(u, dict):
            return {"input_tokens": 0, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 0}
        return {
            "input_tokens": int(u.get("input_tokens") or 0),
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": int(u.get("cache_read_tokens") or u.get("cache_read_input_tokens") or 0),
            "output_tokens": int(u.get("output_tokens") or 0),
            "output_tokens_details": {"thinking_tokens": int(u.get("thinking_tokens") or 0)},
        }

    def _run_once(active_proc, initial_conv):
        conv_id = initial_conv
        text_buf = ""
        last_usage = None
        tool_seen = {}
        tool_done = set()
        got_init = False
        got_result = False
        try:
            if active_proc.stdout:
                for raw_line in active_proc.stdout:
                    line = raw_line.strip()
                    if not line.startswith("{"):
                        if line:
                            _append_evt({"type": "harness_stderr", "timestamp": _iso(_utcnow()), "text": line})
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(ev, dict):
                        continue
                    ts = _iso(_utcnow())
                    kind = ev.get("event")
                    cid = ev.get("conversation_id")
                    if isinstance(cid, str) and cid:
                        conv_id = cid
                    if kind == "init":
                        got_init = True
                        init_obj = ev.get("init") if isinstance(ev.get("init"), dict) else {}
                        eff_m = str(init_obj.get("model") or agy_model)
                        m_upd = {
                            "billing_source": "plan",
                            "billing_label": "Antigravity Plan",
                            "actual_model": eff_m,
                            "resolved_model": eff_m,
                            "updated_at": ts,
                        }
                        if conv_id:
                            m_upd["session_id"] = conv_id
                            m_upd["agy_conversation_id"] = conv_id
                        _write_meta(m_upd)
                        _append_evt({"type": "system", "subtype": "init", "timestamp": ts, "session_id": conv_id, "model": eff_m, "cwd": cwd})
                    elif kind == "step_update":
                        su = ev.get("step_update") if isinstance(ev.get("step_update"), dict) else {}
                        if isinstance(su.get("conversation_id"), str) and su.get("conversation_id"):
                            conv_id = su["conversation_id"]
                        st_type = str(su.get("step_type") or "")
                        st_state = str(su.get("state") or "")
                        delta = su.get("text_delta")
                        if isinstance(delta, str) and delta:
                            text_buf += delta
                        if isinstance(su.get("usage"), dict):
                            last_usage = _translate_usage(su["usage"])
                        if st_type == "tool" and st_state in ("ACTIVE", "DONE", "ERROR"):
                            # agy emits ACTIVE when a tool starts, then DONE/ERROR; inputs live in tool_info.parameters.
                            info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                            step_idx = su.get("step_index")
                            if step_idx is None:
                                # No index: a fresh call on ACTIVE, else pair with the latest unfinished call.
                                pending = [k for k in tool_seen if k[1] is None and k not in tool_done]
                                step_key = pending[-1] if st_state != "ACTIVE" and pending else (conv_id, None, len(tool_seen))
                            else:
                                step_key = (conv_id, step_idx)
                            tool_id = tool_seen.get(step_key)
                            if tool_id is None:
                                tool_id = "agy_%s_%s" % (uuid.uuid4().hex[:6], len(tool_seen))
                                tool_seen[step_key] = tool_id
                                params = info.get("parameters")
                                if not isinstance(params, dict):
                                    params = su.get("args") if isinstance(su.get("args"), dict) else {}
                                params = {k: (_clip(v, _AGY_TOOL_INPUT_CAP) + "… (truncated)" if isinstance(v, str) and len(v) > _AGY_TOOL_INPUT_CAP else v)
                                          for k, v in params.items()}
                                agy_tool_name = str(su.get("tool_name") or info.get("name") or su.get("name") or "tool")
                                _append_evt({
                                    "type": "assistant",
                                    "timestamp": ts,
                                    "session_id": conv_id,
                                    "message": {
                                        "id": "agy_tool_%s" % uuid.uuid4().hex[:8],
                                        "model": agy_model,
                                        "content": [{
                                            "type": "tool_use",
                                            "id": tool_id,
                                            "name": agy_tool_name,
                                            "input": params,
                                        }],
                                        "usage": {"input_tokens": 0, "output_tokens": 0},
                                    },
                                })
                                try:
                                    _scan_tool_use_for_fence(
                                        _resolve_session_project_id("harness:%s" % run_id),
                                        "harness:%s" % run_id,
                                        agy_tool_name,
                                        params,
                                        cwd=cwd,
                                    )
                                except Exception:
                                    pass
                            if st_state in ("DONE", "ERROR") and step_key not in tool_done:
                                tool_done.add(step_key)
                                err = info.get("error") if isinstance(info.get("error"), dict) else {}
                                if st_state == "ERROR":
                                    out_text = str(err.get("message") or err.get("type") or "Tool failed")
                                else:
                                    raw_out = info.get("output")
                                    out_text = raw_out if isinstance(raw_out, str) else ("" if raw_out is None else json.dumps(raw_out, ensure_ascii=False))
                                if len(out_text) > _AGY_TOOL_OUTPUT_CAP:
                                    out_text = _clip(out_text, _AGY_TOOL_OUTPUT_CAP) + "\n… (truncated)"
                                _append_evt({
                                    "type": "user",
                                    "timestamp": ts,
                                    "session_id": conv_id,
                                    "message": {
                                        "role": "user",
                                        "content": [{
                                            "type": "tool_result",
                                            "tool_use_id": tool_id,
                                            "content": out_text or "(no output)",
                                            "is_error": st_state == "ERROR",
                                        }],
                                    },
                                })
                        elif st_type == "agent_response" and st_state == "DONE":
                            msg_txt = text_buf.strip()
                            if msg_txt:
                                _append_evt({
                                    "type": "assistant",
                                    "timestamp": ts,
                                    "session_id": conv_id,
                                    "message": {
                                        "id": "agy_%s" % uuid.uuid4().hex[:8],
                                        "model": agy_model,
                                        "content": [{"type": "text", "text": msg_txt}],
                                        "usage": last_usage or {"input_tokens": 0, "output_tokens": 0},
                                    },
                                })
                            text_buf = ""
                    elif kind == "result":
                        got_result = True
                        res_obj = ev.get("result") if isinstance(ev.get("result"), dict) else {}
                        if isinstance(res_obj.get("conversation_id"), str) and res_obj.get("conversation_id"):
                            conv_id = res_obj["conversation_id"]
                        r_usage = _translate_usage(res_obj.get("usage")) if isinstance(res_obj.get("usage"), dict) else (last_usage or {})
                        r_status = str(res_obj.get("status") or "").upper()
                        r_text = str(res_obj.get("response") or "").strip()
                        r_err = str(res_obj.get("error") or "").strip()
                        is_err = (r_status != "SUCCESS")
                        if text_buf.strip() or (r_text and not last_usage):
                            emit_txt = text_buf.strip() or r_text
                            if emit_txt:
                                _append_evt({
                                    "type": "assistant",
                                    "timestamp": ts,
                                    "session_id": conv_id,
                                    "message": {
                                        "id": "agy_%s" % uuid.uuid4().hex[:8],
                                        "model": agy_model,
                                        "content": [{"type": "text", "text": emit_txt}],
                                        # Never stamp the cumulative r_usage here: an assistant
                                        # event must carry that message's own (per-step) usage.
                                        "usage": last_usage or {"input_tokens": 0, "output_tokens": 0},
                                    },
                                })
                            text_buf = ""
                        if is_err and r_err:
                            _append_evt({"type": "harness_stderr", "timestamp": ts, "text": r_err})
                        res_dur_s = float(res_obj.get("duration_seconds") or 0.0)
                        if res_dur_s <= 0.0:
                            res_dur_s = max(0.0, time.monotonic() - turn_t0)
                        dur_ms = int(round(res_dur_s * 1000))
                        _append_evt({
                            "type": "result",
                            "timestamp": ts,
                            "subtype": "error" if is_err else "success",
                            "is_error": is_err,
                            "session_id": conv_id,
                            "duration_ms": dur_ms,
                            "num_turns": int(res_obj.get("num_turns") or 1),
                            "usage": r_usage,
                            "usage_cumulative": True,
                            "result": r_text or r_err,
                        })
                        res_meta = {
                            "status": "failed" if is_err else "done",
                            "exit_code": 1 if is_err else 0,
                            "updated_at": ts,
                            "finished_at": ts,
                            "duration_s": round(res_dur_s, 1),
                            "turn_started_at": None,
                            "billing_source": "plan",
                            "billing_label": "Antigravity Plan",
                            "actual_model": agy_model,
                            "resolved_model": agy_model,
                            "usage": {
                                "usage": r_usage,
                                "num_turns": int(res_obj.get("num_turns") or 1),
                                "duration_ms": dur_ms,
                                "is_error": is_err,
                                "subtype": "error" if is_err else "success",
                            },
                        }
                        if conv_id:
                            res_meta["session_id"] = conv_id
                            res_meta["agy_conversation_id"] = conv_id
                        _write_meta(res_meta)
        finally:
            stderr_txt = ""
            try:
                if active_proc.stderr:
                    stderr_txt = (active_proc.stderr.read() or "").strip()
            except OSError:
                pass
            rc = active_proc.wait()
        return rc, stderr_txt, got_init, got_result, conv_id

    def _pump():
        try:
            rc, stderr_txt, got_init, got_result, conv_id = _run_once(proc, first_conv)
            if first_conv and not got_init and rc != 0 and "not found" in stderr_txt.lower():
                _append_evt({
                    "type": "harness_stderr",
                    "timestamp": _iso(_utcnow()),
                    "text": "Previous agy conversation not found; starting a fresh native agy conversation with recent context...",
                })
                retry_prompt = fallback_prompt_text or prompt_text
                try:
                    retry_proc = _popen(_build_cmd(retry_prompt, None))
                    _write_meta({"pid": retry_proc.pid, "updated_at": _iso(_utcnow())})
                    rc, stderr_txt, got_init, got_result, conv_id = _run_once(retry_proc, None)
                except OSError as exc:
                    stderr_txt = str(exc)
                    rc = 1

            fin = _iso(_utcnow())
            if stderr_txt:
                _append_evt({"type": "harness_stderr", "timestamp": fin, "text": stderr_txt})
            try:
                cur_m = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
            except (OSError, ValueError):
                cur_m = {}
            if isinstance(cur_m, dict) and cur_m.get("status") == "running":
                upd = {
                    "status": "done" if rc == 0 else "failed",
                    "exit_code": rc,
                    "updated_at": fin,
                    "finished_at": fin,
                    # Process exited without a result event: still record the turn's wall time.
                    "duration_s": round(max(0.0, time.monotonic() - turn_t0), 1),
                    "turn_started_at": None,
                }
                if conv_id and got_init:
                    upd["session_id"] = conv_id
                    upd["agy_conversation_id"] = conv_id
                _write_meta(upd)
                if rc == 0:
                    _schedule_post_turn_auto_rotate(run_id)
        finally:
            with _PARENT_WAKE_LOCK:
                _ACTIVE_PROVIDER_RUNS.discard(cid)
            try:
                _maybe_notify_parent_on_child_done(run_id, observed_running=True)
            except Exception:
                pass
            try:
                _session_ops.fire_idle_waiters(cid, srv=sys.modules[__name__])
            except Exception:
                pass
            try:
                _drain_parent_callback_queue(cid)
            except Exception:
                pass

    cid = "harness:%s" % run_id
    with _PARENT_WAKE_LOCK:
        _ACTIVE_PROVIDER_RUNS.add(cid)
    threading.Thread(target=_pump, daemon=True).start()
    return proc


def _spawn_provider_run_thread(
    run_id,
    model,
    cwd,
    prompt_text,
    effort="",
    permission_mode="acceptEdits",
    meta_updates=None,
    display_text=None,
    session_id=None,
    new_session=False,
    sender="user",
):
    """Run an Antigravity, Codex, or Claude turn asynchronously via providers adapter and log to harness JSONL."""
    meta_path = RUNS_DIR / ("%s.meta.json" % run_id)
    events_path = RUNS_DIR / ("%s.events.jsonl" % run_id)
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    now = _iso(_utcnow())
    with events_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps({
            "type": "harness_user",
            "timestamp": now,
            "sender": sender,
            "text": display_text if display_text is not None else prompt_text,
        }, ensure_ascii=False) + "\n")

    def _runner():
        try:
            res = _providers.run_provider_prompt(
                model=model,
                prompt=prompt_text,
                cwd=cwd,
                effort=effort,
                permission_mode=permission_mode,
                session_id=session_id,
                new_session=new_session,
                extra_env=_thread_env("harness:%s" % run_id),
            )
            fin = _iso(_utcnow())
            txt = str(res.get("text") or "").strip()
            err = str(res.get("error") or "").strip()
            res_sid = res.get("session_id")
            if not _providers.is_valid_uuid(res_sid):
                res_sid = session_id if _providers.is_valid_uuid(session_id) else None
            with events_path.open("a", encoding="utf-8", newline="\n") as handle:
                if txt:
                    handle.write(json.dumps({
                        "type": "assistant",
                        "timestamp": fin,
                        "session_id": res_sid,
                        "message": {
                            "id": "prv_%s" % uuid.uuid4().hex[:8],
                            "content": [{"type": "text", "text": txt}],
                            "usage": {"input_tokens": 0, "output_tokens": 0},
                        },
                    }, ensure_ascii=False) + "\n")
                if err and not res.get("ok"):
                    handle.write(json.dumps({
                        "type": "harness_stderr",
                        "timestamp": fin,
                        "text": err,
                    }, ensure_ascii=False) + "\n")
                handle.write(json.dumps({
                    "type": "result",
                    "timestamp": fin,
                    "subtype": "success" if res.get("ok") else "error",
                    "is_error": not bool(res.get("ok")),
                    "duration_ms": res.get("duration_ms") or 0,
                    "num_turns": 1,
                    "session_id": res_sid,
                    "result": txt or err,
                }, ensure_ascii=False) + "\n")
            try:
                cur_meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
                if not isinstance(cur_meta, dict):
                    cur_meta = {}
                prev_sid = cur_meta.get("session_id")
                final_sid = res_sid or (prev_sid if _providers.is_valid_uuid(prev_sid) else None)
                cur_meta.update({
                    "status": "done" if res.get("ok") else "failed",
                    "updated_at": fin,
                    "finished_at": fin,
                    "duration_s": round((res.get("duration_ms") or 0) / 1000.0, 1),
                    "provider_transport": res.get("transport"),
                    "session_id": final_sid,
                })
                if isinstance(meta_updates, dict):
                    cur_meta.update(meta_updates)
                meta_path.write_text(json.dumps(cur_meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                if res.get("ok"):
                    _schedule_post_turn_auto_rotate(run_id)
            except OSError:
                pass
        finally:
            with _PARENT_WAKE_LOCK:
                _ACTIVE_PROVIDER_RUNS.discard(cid)
            try:
                _maybe_notify_parent_on_child_done(run_id, observed_running=True)
            except Exception:
                pass
            try:
                _session_ops.fire_idle_waiters(cid, srv=sys.modules[__name__])
            except Exception:
                pass
            try:
                _drain_parent_callback_queue(cid)
            except Exception:
                pass

    cid = "harness:%s" % run_id
    with _PARENT_WAKE_LOCK:
        _ACTIVE_PROVIDER_RUNS.add(cid)
    threading.Thread(target=_runner, daemon=True).start()


def _find_howl_bin():
    """Return path to the cross-platform `howl` binary if built or installed on PATH."""
    exe_name = "howl.exe" if os.name == "nt" else "howl"
    local_bin = ROOT / "packages" / "howl" / "bin" / exe_name
    if local_bin.is_file():
        return str(local_bin)
    if os.name == "nt":
        user_bin = pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "wolfepack" / "bin" / "howl.exe"
        if user_bin.is_file():
            return str(user_bin)
    found = shutil.which("howl")
    return found or ""


def _current_wolfeden_url():
    """Return connectable local base URL for the running WolfeDen server."""
    host = str(_SERVER_HOST or "127.0.0.1").strip()
    if host in ("", "0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host
    try:
        port = int(_SERVER_PORT or 4100)
    except (TypeError, ValueError):
        port = 4100
    if port <= 0:
        port = 4100
    return "http://%s:%d" % (host, port)


def _thread_env(thread_id, project_id=None, tier=None, alpha_handle=None):
    """Child-process environment that tells the agent which WolfeDen thread and server it is running in."""
    env = dict(os.environ)
    tid = _validate_thread_id(str(thread_id or ""))
    resolved_pid = str(project_id or "").strip()
    resolved_tier = str(tier or "").strip().lower()
    resolved_handle = str(alpha_handle or "").strip()
    is_den_lead = False
    if tid:
        try:
            dl = _projects.load_den_lead()
            if (str(dl.get("thread_id") or "").strip() == tid) or resolved_tier == "den_lead":
                is_den_lead = True
                resolved_tier = "den_lead"
                resolved_pid = ""
                if not resolved_handle:
                    resolved_handle = str(dl.get("alpha_handle") or "").strip()
        except (OSError, ValueError):
            pass
        if not is_den_lead:
            try:
                st_proj = _projects.load_projects_state()
                t_proj = st_proj.get("thread_projects") or {}
                if not resolved_pid:
                    resolved_pid = str(t_proj.get(tid) or "").strip()
                lead = next(
                    (p for p in (st_proj.get("projects") or []) if isinstance(p, dict)
                     and str(p.get("lead_thread_id") or "").strip() == tid),
                    None,
                )
                if lead is not None:
                    resolved_tier = "alpha"
                    resolved_handle = str(lead.get("lead_alpha_handle") or "").strip()
                    if not resolved_pid:
                        resolved_pid = str(lead.get("id") or "").strip()
            except (OSError, ValueError, LookupError):
                pass
            if (not resolved_tier or not resolved_pid) and tid.startswith("harness:"):
                run_id = tid.split(":", 1)[1]
                try:
                    meta_path, _ = _find_harness_files(run_id)
                    if meta_path.is_file():
                        meta = json.loads(meta_path.read_text(encoding="utf-8"))
                        if isinstance(meta, dict):
                            if not resolved_tier:
                                resolved_tier = str(meta.get("role") or "").strip().lower()
                            if resolved_tier == "den_lead":
                                is_den_lead = True
                                resolved_pid = ""
                            elif not resolved_pid:
                                resolved_pid = str(meta.get("project_id") or "").strip()
                except (OSError, ValueError):
                    pass
        env["WOLFEDEN_THREAD_ID"] = tid
        try:
            env["WOLFEDEN_THREAD_TOKEN"] = _issue_thread_token(
                tid,
                project_id="" if is_den_lead else (resolved_pid or None),
                tier=resolved_tier or None,
                alpha_handle=resolved_handle or None,
            )
        except (OSError, ValueError):
            env.pop("WOLFEDEN_THREAD_TOKEN", None)
    else:
        env.pop("WOLFEDEN_THREAD_ID", None)
        env.pop("WOLFEDEN_THREAD_TOKEN", None)
    if is_den_lead:
        env["WOLFEDEN_SCOPE"] = "den"
        env.pop("WOLFEDEN_PROJECT_ID", None)
    else:
        env.pop("WOLFEDEN_SCOPE", None)
        if resolved_pid:
            env["WOLFEDEN_PROJECT_ID"] = resolved_pid
        else:
            env.pop("WOLFEDEN_PROJECT_ID", None)
    env["WOLFEDEN_URL"] = _current_wolfeden_url()
    return env


def _resolve_caller_from_headers(headers):
    """Resolve who is calling from Authorization / X-WolfeDen-Thread-Id headers.

    Returns a caller dict:
      {"kind": "agent", "authenticated": bool, "thread_id", "tier", "project_id", "alpha_handle", "scope", ...}
      {"kind": "invalid_token", ...} when a bearer token is presented but unknown.
      {"kind": "human", "authenticated": True, "thread_id": "", "tier": "human", ...}
    """
    auth_raw = ""
    thread_raw = ""
    if headers is not None:
        if isinstance(headers, dict):
            for hk, hv in headers.items():
                low_k = str(hk or "").strip().lower()
                if low_k == "authorization" and not auth_raw:
                    auth_raw = str(hv or "")
                elif low_k == "x-wolfeden-thread-id" and not thread_raw:
                    thread_raw = str(hv or "")
        else:
            try:
                auth_raw = str(headers.get("Authorization") or "")
                thread_raw = str(headers.get("X-WolfeDen-Thread-Id") or "")
            except AttributeError:
                pass

    def _blank(kind, authenticated):
        return {
            "kind": kind,
            "authenticated": bool(authenticated),
            "thread_id": "",
            "tier": "",
            "project_id": "",
            "alpha_handle": "",
            "scope": "",
        }

    try:
        dl_cfg = _projects.load_den_lead()
    except (OSError, ValueError):
        dl_cfg = {}
    dl_tid = str(dl_cfg.get("thread_id") or "").strip()
    dl_handle = str(dl_cfg.get("alpha_handle") or "").strip()
    dl_can_solve = bool(dl_cfg.get("can_solve_alpha_permissions", True))

    if auth_raw.strip():
        parts_a = auth_raw.strip().split(None, 1)
        if len(parts_a) == 2 and parts_a[0].lower() == "bearer" and parts_a[1].strip():
            token = parts_a[1].strip()
            rec = _lookup_thread_token(token)
            if rec is None:
                return _blank("invalid_token", False)
            tid = str(rec.get("thread_id") or "").strip()
            tier = str(rec.get("tier") or "pup").strip().lower()
            eff_pid = str(rec.get("project_id") or "").strip()
            eff_handle = str(rec.get("alpha_handle") or "").strip()
            if tid and dl_tid and tid == dl_tid:
                tier = "den_lead"
                eff_pid = ""
                eff_handle = dl_handle or eff_handle
            elif tier == "den_lead":
                # Fail closed: never honor a stale den_lead token once unbound or rebound.
                tier, eff_pid, eff_handle = _resolve_thread_authoritative_identity(tid)
                if tier == "den_lead":
                    tier = "pup"
                    eff_pid = ""
            elif tid:
                try:
                    t_proj = (_projects.load_projects_state() or {}).get("thread_projects") or {}
                    mapped_pid = str(t_proj.get(tid) or "").strip()
                    if mapped_pid:
                        eff_pid = mapped_pid
                except (OSError, ValueError, LookupError):
                    pass
            res = {
                "kind": "agent",
                "authenticated": True,
                "thread_id": tid,
                "tier": tier or "pup",
                "project_id": eff_pid,
                "alpha_handle": eff_handle,
                "scope": "den" if tier == "den_lead" else ("project" if eff_pid else ""),
            }
            if tier == "den_lead":
                res["can_solve_alpha_permissions"] = dl_can_solve
            return res
        return _blank("invalid_token", False)

    if thread_raw.strip():
        tid = _validate_thread_id(thread_raw.strip())
        if not tid:
            return _blank("invalid_token", False)
        tier, project_id, alpha_handle = _resolve_thread_authoritative_identity(tid)
        if tier == "den_lead":
            # Den Lead capabilities always require an authenticated Bearer token.
            return _blank("invalid_token", False)
        return {
            "kind": "agent",
            "authenticated": False,
            "thread_id": tid,
            "tier": tier or "pup",
            "project_id": project_id,
            "alpha_handle": alpha_handle,
            "scope": "project" if project_id else "",
        }

    return {
        "kind": "human",
        "authenticated": True,
        "thread_id": "",
        "tier": "human",
        "project_id": "",
        "alpha_handle": "",
        "scope": "den",
    }


_FENCE_SCAN_WRITE_TOOLS = frozenset({"edit", "write", "multiedit", "notebookedit", "write_file", "edit_file"})
_FENCE_SCAN_READ_TOOLS = frozenset({"read", "glob", "grep", "read_file", "list_dir", "find_by_name", "grep_search"})
_FENCE_SCAN_PATH_KEYS = (
    "file_path", "path", "notebook_path", "TargetFile", "Path", "AbsolutePath", "SearchPath", "directory",
)


def _scan_tool_use_for_fence(project_id, thread_id, tool_name, tool_input, *, cwd=None):
    """Server-side post-turn / stream tool_use scanner logging outside-fence accesses."""
    pid = str(project_id or "").strip()
    if not pid:
        return None
    proj = _projects.get_project(pid)
    if not proj or not str(proj.get("root_cwd") or proj.get("cwd") or "").strip():
        return None
    low = str(tool_name or "").strip().lower()
    if low in _FENCE_SCAN_WRITE_TOOLS:
        is_write = True
    elif low in _FENCE_SCAN_READ_TOOLS:
        is_write = False
    else:
        return None
    target = ""
    if isinstance(tool_input, dict):
        for key in _FENCE_SCAN_PATH_KEYS:
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                target = val.strip()
                break
    if not target:
        return None
    fence = _permissions.evaluate_project_path_fence(proj, target, is_write=is_write, cwd=cwd)
    if fence.get("allowed"):
        return None
    return _projects.append_fence_event(
        pid,
        {
            "thread_id": str(thread_id or ""),
            "tool": str(tool_name or ""),
            "target_path": fence.get("resolved_path") or target,
            "kind": "write_outside_fence" if is_write else "read_outside_fence",
            "mode": str(proj.get("isolation_mode") or "write_fenced"),
            "detail": fence.get("reason") or "",
        },
        projects_dir=_projects._resolve_projects_dir(),
    )


def _cold_worker_permission_mode(mode):
    """Map API permission modes to values accepted by howl.exe / packrun.ps1 (acceptEdits, plan, default)."""
    cleaned = str(mode or "acceptEdits").strip()
    if cleaned == "plan":
        return "plan"
    if cleaned == "manual":
        return "default"
    return "acceptEdits"


def _launch_worker(model, cwd, permission_mode, run_id, label, task_file, resume_session_id="", effort="", role="", parent_session_id="", sender="user"):
    env = _thread_env("harness:%s" % run_id, tier=role or None)
    cold_mode = _cold_worker_permission_mode(permission_mode)
    parent_ref = _safe_optional_parent_ref(parent_session_id) or ""
    howl_bin = _find_howl_bin()
    if howl_bin:
        args = [
            howl_bin, "run",
            "--repo", str(ROOT),
            "--model", model,
            "--cwd", cwd,
            "--permission-mode", cold_mode,
            "--run-id", run_id,
            "--sender", str(sender or "user"),
            "--task-file", task_file,
        ]
        if label:
            args += ["--label", label]
        if role:
            args += ["--role", role]
        if resume_session_id and _providers.is_valid_uuid(resume_session_id):
            args += ["--resume", resume_session_id]
        if effort:
            args += ["--effort", effort]
        if parent_ref:
            args.append("--parent=" + parent_ref)
        return _spawn_detached(args, cwd=cwd, env=env)

    args = [
        "powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", RUN_WORKER,
        "-Model", model,
        "-Cwd", cwd,
        "-PermissionMode", cold_mode,
        "-RunId", run_id,
        "-Sender", str(sender or "user"),
        "-TaskFile", task_file,
    ]
    if label:
        args += ["-Label", label]
    if role:
        args += ["-Role", role]
    if resume_session_id and _providers.is_valid_uuid(resume_session_id):
        args += ["-ResumeSessionId", resume_session_id]
    if effort:
        args += ["-Effort", effort]
    if parent_ref:
        args += ["-ParentSessionId", parent_ref]
    return _spawn_detached(args, cwd=cwd, env=env)


_PS_SINGLE_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")


def _ps_quote(value):
    s = str(value)
    for q in _PS_SINGLE_QUOTES:
        s = s.replace(q, q + q)
    return "'" + s + "'"


def _spawn_claude_reply(session_id, cwd, task_file, model="", effort="", permission_mode="acceptEdits", thread_id=None):
    cli_mode = _permissions.normalize_claude_cli_permission_mode(permission_mode)
    extra_flags = ""
    if model:
        extra_flags += " --model " + _ps_quote(model)
    if effort:
        extra_flags += " --effort " + _ps_quote(effort)
    for extra_dir in _permissions.get_effective_additional_dirs(cwd=cwd):
        extra_flags += " --add-dir " + _ps_quote(extra_dir)
    script = (
        "$ErrorActionPreference = 'Continue'; "
        "try { [System.IO.File]::ReadAllText(%s, [System.Text.Encoding]::UTF8) | claude --resume %s%s -p "
        "--permission-mode %s --output-format stream-json --verbose | Out-Null } "
        "catch { } finally { Remove-Item -LiteralPath %s -Force -ErrorAction SilentlyContinue }"
    ) % (_ps_quote(task_file), _ps_quote(session_id), extra_flags, _ps_quote(cli_mode), _ps_quote(task_file))
    canonical_tid = thread_id or ("claude:%s" % session_id)
    proc = _spawn_detached(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        cwd=cwd,
        env=_thread_env(canonical_tid),
    )
    _invalidate_sessions_cache()
    return proc


def _find_claude_exe():
    found = shutil.which("claude")
    if found:
        return found
    candidate = pathlib.Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    return str(candidate) if candidate.is_file() else "claude"


def _find_ccr_wrapper():
    appdata = os.environ.get("APPDATA")
    if appdata:
        cand = pathlib.Path(appdata) / "claude-code-router" / "bin" / "ccr-claude-code-wrapper-claude-code.cmd"
        if cand.is_file():
            return cand
    home_cand = pathlib.Path.home() / ".claude-code-router" / "bin" / "ccr-claude-code-wrapper-claude-code"
    if home_cand.is_file():
        return home_cand
    return None


MAX_PENDING_APPROVALS_PER_SESSION = 50
MAX_APPROVAL_INPUT_PREVIEW_CHARS = 2000


def _format_approval_input_preview(tool_input, max_chars=MAX_APPROVAL_INPUT_PREVIEW_CHARS):
    try:
        raw = json.dumps(tool_input if isinstance(tool_input, dict) else {}, ensure_ascii=False)
    except (TypeError, ValueError):
        raw = "{}"
    cleaned = _permissions.strip_ansi(raw)
    if len(cleaned) > max_chars:
        return cleaned[: max(0, max_chars - 3)] + "..."
    return cleaned


def _build_session_updated_permissions(rule=None, directory=None):
    """Build Claude stdio updatedPermissions strictly from validated rules/dirs with destination='session'."""
    updates = []
    if isinstance(rule, str) and rule.strip():
        cleaned = rule.strip()
        m = re.match(r"^([A-Za-z0-9_.:-]+)\((.*)\)$", cleaned)
        if m:
            rule_obj = {"toolName": m.group(1), "ruleContent": m.group(2)}
        else:
            rule_obj = {"toolName": cleaned}
        updates.append({
            "type": "addRules",
            "rules": [rule_obj],
            "behavior": "allow",
            "destination": "session",
        })
    if isinstance(directory, str) and directory.strip():
        updates.append({
            "type": "addDirectories",
            "directories": [directory.strip()],
            "destination": "session",
        })
    return updates


def _has_nested_safety_escalation(obj, *, _depth=0, _max_depth=10):
    """Recursively detect safetyCheck or classifier_approvable=False in nested decision_reason objects."""
    if _depth > _max_depth:
        return False
    if isinstance(obj, dict):
        if (
            obj.get("type") == "safetyCheck"
            or obj.get("decision_reason_type") == "safetyCheck"
            or obj.get("decisionReasonType") == "safetyCheck"
        ):
            return True
        if obj.get("classifier_approvable") is False or obj.get("classifierApprovable") is False:
            return True
        for val in obj.values():
            if isinstance(val, (dict, list, tuple)):
                if _has_nested_safety_escalation(val, _depth=_depth + 1, _max_depth=_max_depth):
                    return True
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            if isinstance(item, (dict, list, tuple)):
                if _has_nested_safety_escalation(item, _depth=_depth + 1, _max_depth=_max_depth):
                    return True
    return False


class _ApprovalRegistry:
    """Thread-safe in-memory registry of live mid-turn stdio approval requests."""

    _INTERNAL_KEYS = frozenset({"_raw_input", "_permission_suggestions", "_cwd", "_worker_id"})

    def __init__(self, max_per_session=MAX_PENDING_APPROVALS_PER_SESSION):
        self._lock = threading.RLock()
        self._max_per_session = max(1, int(max_per_session))
        self._by_session = {}
        self._in_flight = set()
        self._version = 0

    @property
    def version(self):
        return self._version

    def add(self, session_key, request_id, public_entry, internal_data=None):
        sk = str(session_key or "").strip()
        rid = str(request_id or "").strip()
        if not sk or not rid:
            return None
        pub = {
            k: v
            for k, v in dict(public_entry or {}).items()
            if k not in self._INTERNAL_KEYS and not str(k).startswith("_")
        }
        internal = dict(internal_data or {})
        with self._lock:
            od = self._by_session.get(sk)
            if od is None:
                od = collections.OrderedDict()
                self._by_session[sk] = od
            if rid not in od:
                while len(od) >= self._max_per_session:
                    evicted_rid, _ = od.popitem(last=False)
                    self._in_flight.discard((sk, evicted_rid))
            od[rid] = {"public": pub, "internal": internal}
            self._in_flight.discard((sk, rid))
            self._version += 1
            return dict(pub)

    def get(self, session_key, request_id):
        sk = str(session_key or "").strip()
        rid = str(request_id or "").strip()
        if not sk or not rid:
            return None
        with self._lock:
            od = self._by_session.get(sk)
            if not od or rid not in od:
                return None
            rec = od[rid]
            return {"public": dict(rec["public"]), "internal": dict(rec["internal"])}

    def begin_send(self, session_key, request_id):
        """Atomically claim a pending approval for stdin send.

        Returns ("ok", entry_dict), ("in_flight", None), or ("missing", None).
        """
        sk = str(session_key or "").strip()
        rid = str(request_id or "").strip()
        if not sk or not rid:
            return "missing", None
        with self._lock:
            od = self._by_session.get(sk)
            if not od or rid not in od:
                return "missing", None
            key = (sk, rid)
            if key in self._in_flight:
                return "in_flight", None
            self._in_flight.add(key)
            rec = od[rid]
            return "ok", {"public": dict(rec["public"]), "internal": dict(rec["internal"])}

    def abort_send(self, session_key, request_id):
        sk = str(session_key or "").strip()
        rid = str(request_id or "").strip()
        with self._lock:
            self._in_flight.discard((sk, rid))

    def pop(self, session_key, request_id):
        sk = str(session_key or "").strip()
        rid = str(request_id or "").strip()
        if not sk or not rid:
            return None
        with self._lock:
            self._in_flight.discard((sk, rid))
            od = self._by_session.get(sk)
            if not od or rid not in od:
                return None
            rec = od.pop(rid)
            if not od:
                self._by_session.pop(sk, None)
            self._version += 1
            return {"public": dict(rec["public"]), "internal": dict(rec["internal"])}

    def cancel(self, session_key, request_id):
        return self.pop(session_key, request_id) is not None

    def clear_session(self, session_key, worker_id=None):
        sk = str(session_key or "").strip()
        if not sk:
            return 0
        with self._lock:
            od = self._by_session.get(sk)
            if not od:
                return 0
            if worker_id is None:
                self._by_session.pop(sk, None)
                for rid in od.keys():
                    self._in_flight.discard((sk, rid))
                self._version += 1
                return len(od)
            to_remove = [
                rid for rid, rec in od.items()
                if rec["internal"].get("_worker_id") == worker_id
            ]
            for rid in to_remove:
                od.pop(rid, None)
                self._in_flight.discard((sk, rid))
            if not od:
                self._by_session.pop(sk, None)
            if to_remove:
                self._version += 1
            return len(to_remove)

    def has_pending(self, session_key):
        sk = str(session_key or "").strip()
        if not sk:
            return False
        with self._lock:
            od = self._by_session.get(sk)
            return bool(od)

    def list_for_session(self, session_key):
        sk = str(session_key or "").strip()
        if not sk:
            return []
        with self._lock:
            od = self._by_session.get(sk)
            if not od:
                return []
            return [dict(rec["public"]) for rec in od.values()]

    def list_for_project(self, project_id, thread_projects=None):
        pid = str(project_id or "").strip()
        if not pid:
            return []
        tp = thread_projects if isinstance(thread_projects, dict) else {}
        out = []
        with self._lock:
            for sk, od in self._by_session.items():
                for rec in od.values():
                    pub = rec["public"]
                    entry_pid = str(pub.get("project_id") or "").strip() or str(tp.get(sk) or "").strip()
                    if entry_pid == pid:
                        out.append(dict(pub))
        return out

    def list_all(self, *, thread_projects=None, projects_by_id=None, sessions_by_id=None, project_id=None):
        """Return all pending approvals across sessions, enriched with project and thread role metadata."""
        tp = thread_projects if isinstance(thread_projects, dict) else {}
        p_map = projects_by_id if isinstance(projects_by_id, dict) else {}
        s_map = sessions_by_id if isinstance(sessions_by_id, dict) else {}
        filter_pid = str(project_id or "").strip() if project_id is not None else None
        snapshot = []
        with self._lock:
            for sk, od in self._by_session.items():
                for rec in od.values():
                    snapshot.append((sk, dict(rec["public"])))
        out = []
        for sk, pub in snapshot:
            sess = s_map.get(sk) if isinstance(s_map.get(sk), dict) else {}
            entry_pid = str(pub.get("project_id") or "").strip() or str(tp.get(sk) or "").strip()
            if filter_pid is not None and entry_pid != filter_pid:
                continue
            proj = p_map.get(entry_pid) if isinstance(p_map.get(entry_pid), dict) else {}
            role = str(sess.get("role") or "").strip().lower()
            if not role and entry_pid and str(proj.get("lead_thread_id") or "").strip() == sk:
                role = "alpha"
            if not role:
                try:
                    resolved_tier, _rp, _rh = _resolve_thread_authoritative_identity(sk)
                    role = resolved_tier
                except Exception:
                    role = "pup"
            pub["session_key"] = str(pub.get("session_key") or sk)
            pub["project_id"] = entry_pid
            pub["project_name"] = str(proj.get("name") or "") if entry_pid else ""
            pub["thread_role"] = role
            pub["escalated_to_human"] = bool(pub.get("escalated_to_human", False))
            out.append(pub)
        return out

    def mark_escalated(self, session_key, request_id, escalated_by=""):
        sk = str(session_key or "").strip()
        rid = str(request_id or "").strip()
        if not sk or not rid:
            return None
        with self._lock:
            self._in_flight.discard((sk, rid))
            od = self._by_session.get(sk)
            if not od or rid not in od:
                return None
            pub = od[rid]["public"]
            pub["escalated_to_human"] = True
            pub["human_only"] = True
            pub["permission_tier"] = 3
            pub["escalated_by"] = str(escalated_by or "")
            pub["escalated_at"] = _iso(_utcnow())
            od[rid]["internal"]["_permission_tier"] = 3
            self._version += 1
            return dict(pub)

    def count_for_session(self, session_key):
        sk = str(session_key or "").strip()
        if not sk:
            return 0
        with self._lock:
            od = self._by_session.get(sk)
            return len(od) if od else 0

    def signature_for_session(self, session_key):
        sk = str(session_key or "").strip()
        if not sk:
            return ()
        with self._lock:
            od = self._by_session.get(sk)
            return tuple(od.keys()) if od else ()


_APPROVALS = _ApprovalRegistry()


class _WarmWorker:
    """Persistent bidirectional stream-json CLI process for a single WolfeDen conversation."""

    def __init__(self, session_key, source, session_id, cwd, model="", effort="",
                 permission_mode="acceptEdits", run_id="", label="", new_session=False,
                 auto_close_after_turn=False, on_evict=None, add_dirs=None,
                 permissions_fingerprint=None):
        self.session_key = session_key
        self.worker_id = uuid.uuid4().hex
        self.source = source
        self.session_id = session_id
        self.cwd = cwd
        self.model = model or ""
        self.effort = effort or ""
        self.permission_mode = permission_mode or "acceptEdits"
        self.add_dirs = (
            tuple(add_dirs)
            if add_dirs is not None
            else tuple(_permissions.get_effective_additional_dirs(cwd=cwd))
        )
        self.permissions_fingerprint = (
            permissions_fingerprint
            if permissions_fingerprint is not None
            else _permissions.get_permissions_fingerprint(cwd=cwd)
        )
        self.run_id = run_id or ""
        self.label = label or ""
        self.new_session = bool(new_session)
        self.auto_close_after_turn = bool(auto_close_after_turn)
        self._on_evict = on_evict
        self.proc = None
        self.busy = False
        self.turns = 0
        self.last_active = time.time()
        self._closing = False
        self._lock = threading.Lock()
        self._settings_override_path = None
        self._meta_path = (RUNS_DIR / ("%s.meta.json" % self.run_id)) if self.source == "harness" and self.run_id else None
        self._events_path = (RUNS_DIR / ("%s.events.jsonl" % self.run_id)) if self.source == "harness" and self.run_id else None

    def matches(self, model, effort, permission_mode=None, add_dirs=None, permissions_fingerprint=None):
        if (model or "") != self.model or (effort or "") != self.effort:
            return False
        if permission_mode is not None:
            want_mode = _permissions.normalize_claude_cli_permission_mode(permission_mode)
            have_mode = _permissions.normalize_claude_cli_permission_mode(self.permission_mode)
            if want_mode != have_mode:
                return False
        if add_dirs is not None and tuple(add_dirs) != self.add_dirs:
            return False
        if permissions_fingerprint is not None and permissions_fingerprint != self.permissions_fingerprint:
            return False
        return True

    def _cleanup_settings_override(self):
        with self._lock:
            path = self._settings_override_path
            self._settings_override_path = None
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass

    def is_alive(self):
        return self.proc is not None and self.proc.poll() is None

    def _update_harness_meta(self, updates):
        if self._meta_path is None:
            return
        try:
            _update_harness_meta_atomic(self._meta_path, updates, run_id=self.run_id)
        except OSError:
            pass

    def _append_harness_line(self, line_text):
        if self._events_path is None:
            return
        try:
            self._events_path.parent.mkdir(parents=True, exist_ok=True)
            with self._events_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(line_text + "\n")
        except OSError:
            pass

    def start(self):
        claude_exe = _find_claude_exe()
        env = _thread_env(self.session_key)
        env.pop("CLAUDECODE", None)
        stream_flags = ["-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]

        if not _providers.is_valid_uuid(self.session_id):
            self.session_id = str(uuid.uuid4())
            self.new_session = True

        add_dir_flags = []
        for extra_dir in self.add_dirs:
            try:
                safe_dir = _permissions.validate_directory(extra_dir, must_exist=True)
            except ValueError:
                continue
            add_dir_flags += ["--add-dir", safe_dir]

        raw_mode = self.permission_mode if self.permission_mode in ALLOWED_PERMISSION_MODES else "acceptEdits"
        cli_mode = _permissions.normalize_claude_cli_permission_mode(raw_mode)
        eff_mode = str(self.permission_mode or "").strip()
        prompt_tool_flags = (
            ["--permission-prompt-tool=stdio"]
            if eff_mode != "bypassPermissions" and cli_mode != "bypassPermissions"
            else []
        )

        if self.source == "claude":
            cmd = [claude_exe] + stream_flags + ["--permission-mode", cli_mode] + prompt_tool_flags + add_dir_flags
            if self.new_session:
                cmd += ["--session-id", self.session_id]
            else:
                cmd += ["--resume", self.session_id]
            if self.model:
                cmd += ["--model", self.model]
            if self.effort:
                cmd += ["--effort", self.effort]
        else:
            cli_args = list(stream_flags) + ["--permission-mode", cli_mode] + prompt_tool_flags + add_dir_flags
            if self.session_id and not self.new_session:
                cli_args += ["--resume", self.session_id]
            elif self.session_id and self.new_session:
                cli_args += ["--session-id", self.session_id]
            if self.effort:
                cli_args += ["--effort", self.effort]
            if cli_mode != "plan":
                cli_args += ["--allowedTools", ",".join(_HARNESS_ALLOWED_TOOLS)]

            if self.model.startswith("claude-"):
                claude_alias_map = {"claude-fable": "fable", "claude-opus": "opus", "claude-sonnet": "sonnet"}
                cli_model = claude_alias_map.get(self.model, "opus")
                cmd = [claude_exe, "--model", cli_model] + cli_args
            else:
                wrapper = _find_ccr_wrapper()
                if wrapper is None:
                    raise OSError("CCR wrapper not found")
                if self.model.startswith(("OpenRouter/", "vLLM/", "basalt/", "Basalt/")):
                    resolved = self.model
                elif self.model.lower() == "qwen4-35b-a3b-nvfp4":
                    resolved = f"basalt/{self.model}"
                else:
                    resolved = _HARNESS_MODEL_MAP.get(self.model, _HARNESS_MODEL_MAP["deepseek"])
                override_path = _providers.build_ccr_settings_override(resolved, env, cwd=self.cwd)
                self._settings_override_path = override_path
                # Keep CCR's stdio stream clean for stream-json + --permission-prompt-tool=stdio
                # control_request/control_response frames (never hijack stdin or inject remote text).
                env["CCR_REMOTE_SYNC_ENABLED"] = "0"
                env["CCR_REMOTE_SYNC_INJECT_STDIN"] = "0"
                env["CODEXL_REMOTE_SYNC_ENABLED"] = "0"
                env["CODEXL_REMOTE_SYNC_INJECT_STDIN"] = "0"
                env["CCR_BOT_GATEWAY_ENABLED"] = "false"
                env["CODEXL_BOT_GATEWAY_ENABLED"] = "false"
                extra_settings = ["--settings", override_path] if override_path else []
                if os.name == "nt":
                    cmd = ["cmd.exe", "/d", "/c", str(wrapper), "--model", resolved] + extra_settings + cli_args
                else:
                    cmd = [str(wrapper), "--model", resolved] + extra_settings + cli_args

        kwargs = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
            "cwd": self.cwd,
            "env": env,
            "bufsize": 1,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True
        try:
            self.proc = subprocess.Popen(cmd, **kwargs)
        except Exception:
            self._cleanup_settings_override()
            raise
        threading.Thread(target=self._reader_loop, daemon=True).start()

    def _send_control_error(self, request_id, error_message):
        with self._lock:
            if not self.is_alive() or self.proc.stdin is None:
                return
            envelope = {
                "type": "control_response",
                "response": {
                    "subtype": "error",
                    "request_id": str(request_id),
                    "error": str(error_message or "Unsupported control request"),
                },
            }
            try:
                self.proc.stdin.write(json.dumps(envelope, ensure_ascii=False) + "\n")
                self.proc.stdin.flush()
                self.last_active = time.time()
            except (OSError, ValueError):
                pass

    def _handle_control_request(self, ev):
        request_id = str(ev.get("request_id") or "").strip()
        req = ev.get("request")
        if not request_id:
            return
        if not isinstance(req, dict) or req.get("subtype") != "can_use_tool":
            self._send_control_error(request_id, "Unsupported control request subtype")
            return

        raw_tool_name = _permissions.strip_ansi(
            str(req.get("tool_name") or req.get("toolName") or "")
        ).strip()
        raw_display_name = _permissions.strip_ansi(
            str(req.get("display_name") or req.get("displayName") or "")
        ).strip()
        raw_input = req.get("input")
        tool_input = raw_input if isinstance(raw_input, dict) else {}
        tool_use_id = str(
            req.get("tool_use_id") or req.get("toolUseID") or req.get("toolUseId") or ""
        ).strip()
        blocked_path = _permissions.strip_ansi(
            str(req.get("blocked_path") or req.get("blockedPath") or "")
        ).strip()

        raw_reason = req.get("decision_reason")
        if raw_reason is None:
            raw_reason = req.get("decisionReason")
        raw_reason_type = req.get("decision_reason_type")
        if raw_reason_type is None:
            raw_reason_type = req.get("decisionReasonType")
        if isinstance(raw_reason, dict):
            if not raw_reason_type:
                raw_reason_type = (
                    raw_reason.get("type")
                    or raw_reason.get("decision_reason_type")
                    or raw_reason.get("decisionReasonType")
                    or ""
                )
            reason_text = raw_reason.get("reason") or raw_reason.get("message") or ""
            if not reason_text and isinstance(raw_reason.get("reasons"), list):
                parts_r = []
                for item in raw_reason["reasons"]:
                    if isinstance(item, dict):
                        t = item.get("reason") or item.get("message") or ""
                        if t:
                            parts_r.append(str(t))
                    elif isinstance(item, str) and item.strip():
                        parts_r.append(item.strip())
                reason_text = "; ".join(parts_r)
            decision_reason = _permissions.strip_ansi(str(reason_text)).strip()
        else:
            decision_reason = _permissions.strip_ansi(str(raw_reason or "")).strip()
        decision_reason_type = _permissions.strip_ansi(str(raw_reason_type or "")).strip()

        if "classifier_approvable" in req:
            classifier_approvable = req.get("classifier_approvable")
        elif "classifierApprovable" in req:
            classifier_approvable = req.get("classifierApprovable")
        else:
            classifier_approvable = None

        is_safety_check = (
            decision_reason_type == "safetyCheck"
            or (decision_reason_type == "subcommandResults" and classifier_approvable is False)
            or (isinstance(raw_reason, (dict, list)) and _has_nested_safety_escalation(raw_reason))
            or any(
                _has_nested_safety_escalation(req.get(k))
                for k in ("reasons", "subcommandResults", "subcommand_results", "results")
                if isinstance(req.get(k), (dict, list))
            )
        )

        sugg = _permissions.suggest_denial_fix(
            raw_tool_name,
            tool_input,
            message=decision_reason,
            cwd=self.cwd,
        )
        tool_name = raw_tool_name or sugg.get("tool_name") or "Tool"
        display_name = raw_display_name or tool_name
        protected_blocked = bool(
            sugg.get("protected_blocked")
            or (blocked_path and _permissions.is_protected_secret_target(blocked_path))
        )

        suggested_rule = sugg.get("suggested_rule")
        suggested_directory = sugg.get("suggested_directory")

        if not protected_blocked and not is_safety_check and not suggested_directory and blocked_path:
            if not _permissions._has_control_chars(blocked_path) and not blocked_path.startswith("-"):
                try:
                    bp = pathlib.Path(blocked_path).expanduser()
                    cand_dir = None
                    if bp.exists() and bp.is_dir():
                        cand_dir = bp.resolve()
                    elif bp.parent.exists() and bp.parent.is_dir():
                        cand_dir = bp.parent.resolve()
                    if cand_dir is not None:
                        try:
                            norm_dir = _permissions.validate_directory(str(cand_dir), must_exist=True)
                        except ValueError:
                            norm_dir = None
                        if norm_dir and not _permissions._is_within_dir(cand_dir, self.cwd):
                            suggested_directory = norm_dir
                except OSError:
                    pass

        if protected_blocked or is_safety_check:
            suggested_rule = None
            suggested_directory = None

        target_summary = _permissions.strip_ansi(
            str(sugg.get("target_summary") or blocked_path or tool_name or "")
        ).strip()[:160]

        proj_id = _resolve_session_project_id(self.session_key)
        proj = _projects.get_project(proj_id) if proj_id else None
        eval_res = _permissions.evaluate_project_permission(
            proj,
            tool_name,
            tool_input,
            cwd=self.cwd,
            blocked_path=blocked_path,
            decision_reason=decision_reason,
            is_safety_check=is_safety_check,
            protected_blocked=protected_blocked,
            projects_dir=_projects._resolve_projects_dir(),
        )
        if proj is not None and eval_res.get("decision") == "auto_approve":
            try:
                self.send_control_response(request_id, allow=True, raw_input=tool_input)
                try:
                    _permissions.record_project_permission_audit(
                        proj["id"],
                        {
                            "tier": "1",
                            "decision": "auto_approved",
                            "tool_name": tool_name,
                            "target_summary": target_summary,
                            "matched_preset": eval_res.get("matched_preset") or "",
                            "matched_rule_id": eval_res.get("matched_rule_id") or "",
                            "rule": eval_res.get("matched_rule") or "",
                            "session_key": self.session_key,
                            "actor_tier": "system",
                            "detail": eval_res.get("reason") or "",
                        },
                        projects_dir=_projects._resolve_projects_dir(),
                    )
                except (OSError, ValueError):
                    pass
                return
            except (OSError, ValueError):
                pass

        public_entry = {
            "request_id": request_id,
            "session_key": self.session_key,
            "tool_name": tool_name,
            "display_name": display_name,
            "tool_use_id": tool_use_id,
            "target_summary": target_summary,
            "input_preview": _format_approval_input_preview(tool_input),
            "blocked_path": blocked_path,
            "decision_reason": decision_reason,
            "decision_reason_type": decision_reason_type,
            "is_safety_check": is_safety_check,
            "protected_blocked": protected_blocked,
            "suggested_rule": suggested_rule,
            "suggested_directory": suggested_directory,
            "permission_tier": eval_res["tier"],
            "human_only": bool(eval_res["tier"] == 3),
            "tier3_reasons": list(eval_res.get("tier3_reasons") or []),
            "project_id": proj["id"] if proj else "",
            "created_at": _iso(_utcnow()),
        }
        internal_data = {
            "_raw_input": tool_input,
            "_cwd": self.cwd or "",
            "_worker_id": self.worker_id,
            "_project_id": proj["id"] if proj else "",
            "_permission_tier": eval_res["tier"],
        }
        _APPROVALS.add(self.session_key, request_id, public_entry, internal_data)

    def send_control_response(
        self,
        request_id,
        *,
        allow,
        raw_input=None,
        updated_permissions=None,
        deny_message="",
    ):
        with self._lock:
            if not self.is_alive() or self.proc.stdin is None:
                raise OSError("worker process exited")
            if allow:
                resp_body = {
                    "behavior": "allow",
                    "updatedInput": raw_input if isinstance(raw_input, dict) else {},
                }
                if isinstance(updated_permissions, list) and updated_permissions:
                    resp_body["updatedPermissions"] = updated_permissions
            else:
                clean_msg = _permissions.strip_ansi(str(deny_message or "")).strip()
                if not clean_msg:
                    clean_msg = "Denied by user in WolfeDen"
                if len(clean_msg) > 500:
                    clean_msg = clean_msg[:500]
                resp_body = {
                    "behavior": "deny",
                    "message": clean_msg,
                    "interrupt": False,
                }
            envelope = {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": str(request_id),
                    "response": resp_body,
                },
            }
            self.proc.stdin.write(json.dumps(envelope, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
            self.last_active = time.time()

    def _reader_loop(self):
        proc = self.proc
        try:
            if proc is None or proc.stdout is None:
                return
            for raw_line in proc.stdout:
                line = raw_line.rstrip("\r\n")
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("[claude-code:unrecognized_model]"):
                    continue
                if "We're changing auto mode to no longer charge for classifier" in stripped:
                    continue
                if stripped.startswith("{"):
                    try:
                        ev = json.loads(stripped)
                    except ValueError:
                        ev = None
                    if isinstance(ev, dict):
                        ev_type = ev.get("type")
                        if ev_type == "control_request":
                            self._handle_control_request(ev)
                            continue
                        if ev_type == "control_cancel_request":
                            req_id = str(ev.get("request_id") or "").strip()
                            if req_id:
                                _APPROVALS.cancel(self.session_key, req_id)
                            continue
                    if self.source == "harness":
                        self._append_harness_line(stripped)
                    if isinstance(ev, dict):
                        ev_sid = ev.get("session_id")
                        if isinstance(ev_sid, str) and ev_sid and ev_sid != self.session_id:
                            self.session_id = ev_sid
                            if self.source == "harness":
                                self._update_harness_meta({"session_id": ev_sid, "updated_at": _iso(_utcnow())})
                        if ev.get("type") == "result":
                            if ev.get("is_error") and _session_ops.is_auth_error_text(str(ev.get("result") or "")):
                                _session_ops.reset_claude_auth_cache()
                            _APPROVALS.clear_session(self.session_key, worker_id=self.worker_id)
                            with self._lock:
                                self.busy = False
                                self.last_active = time.time()
                            if self.source == "harness":
                                now = _iso(_utcnow())
                                self._update_harness_meta({
                                    "status": "error" if ev.get("is_error") else "done",
                                    "updated_at": now,
                                    "finished_at": now,
                                    "usage": {
                                        "usage": ev.get("usage"),
                                        "total_cost_usd": ev.get("total_cost_usd"),
                                        "num_turns": ev.get("num_turns"),
                                        "duration_ms": ev.get("duration_ms"),
                                        "is_error": ev.get("is_error"),
                                        "subtype": ev.get("subtype"),
                                    },
                                })
                                if not ev.get("is_error"):
                                    _schedule_post_turn_auto_rotate(self.run_id)
                            if self.source == "harness":
                                _schedule_child_done_notification(self.run_id, observed_running=True)
                            if self.source in ("harness", "claude"):
                                _session_ops.schedule_idle_notifications(
                                    self.session_key,
                                    status_override=(
                                        "error" if ev.get("is_error")
                                        else ("done" if self.source == "harness" else "idle")
                                    ),
                                    srv=sys.modules[__name__],
                                )
                            _schedule_parent_queue_drain(self.session_key)
                            if self.auto_close_after_turn:
                                self._closing = True
                                try:
                                    if proc.stdin:
                                        proc.stdin.close()
                                except OSError:
                                    pass
                                if self._on_evict is not None:
                                    try:
                                        self._on_evict(self)
                                    except Exception:
                                        pass
                                break
                elif self.source == "harness":
                    self._append_harness_line(json.dumps({
                        "type": "harness_stderr",
                        "timestamp": _iso(_utcnow()),
                        "text": stripped,
                    }, ensure_ascii=False))
        except (OSError, ValueError):
            pass
        finally:
            _APPROVALS.clear_session(self.session_key, worker_id=self.worker_id)
            with self._lock:
                was_busy = self.busy
                self.busy = False
                self.last_active = time.time()
            if self.source == "harness" and was_busy and not self._closing:
                now = _iso(_utcnow())
                self._update_harness_meta({"status": "done", "updated_at": now, "finished_at": now})
                _schedule_post_turn_auto_rotate(self.run_id)
                _schedule_child_done_notification(self.run_id, observed_running=True)
            if self.source in ("harness", "claude") and was_busy and not self._closing:
                _session_ops.schedule_idle_notifications(
                    self.session_key,
                    status_override=("done" if self.source == "harness" else "idle"),
                    srv=sys.modules[__name__],
                )
            if was_busy:
                _schedule_parent_queue_drain(self.session_key)
            if self.auto_close_after_turn and proc is not None:
                try:
                    if proc.stdin:
                        proc.stdin.close()
                except OSError:
                    pass
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=2)
                    except (OSError, subprocess.SubprocessError):
                        pass
                if proc.poll() is None:
                    _kill_pid_tree(proc.pid)
                if self._on_evict is not None:
                    try:
                        self._on_evict(self)
                    except Exception:
                        pass
            self._cleanup_settings_override()

    def send_turn(self, prompt_text, display_text=None, clear_pending_compaction=False, sender="user"):
        with self._lock:
            if not self.is_alive():
                raise OSError("warm worker process exited")
            if self.busy:
                raise RuntimeError("warm worker is already running a turn")
            payload = json.dumps({"type": "user", "message": {"role": "user", "content": prompt_text}}, ensure_ascii=False)
            self.proc.stdin.write(payload + "\n")
            self.proc.stdin.flush()
            now = _iso(_utcnow())
            if self.source == "harness":
                self._append_harness_line(json.dumps({
                    "type": "harness_user",
                    "timestamp": now,
                    "sender": sender,
                    "text": display_text if display_text is not None else prompt_text,
                }, ensure_ascii=False))
                meta_upd = {
                    "status": "running",
                    "pid": self.proc.pid,
                    "warm": not self.auto_close_after_turn,
                    "updated_at": now,
                    "finished_at": None,
                    # Clear stale turn-end evidence so a follow-up turn is never read as a ghost.
                    "exit_code": None,
                    "last_turn_sender": sender,
                    "triggered_by_callback": (sender == "beta_callback"),
                }
                if self.session_id:
                    meta_upd["session_id"] = self.session_id
                if clear_pending_compaction:
                    meta_upd["pending_compaction_summary"] = None
                self._update_harness_meta(meta_upd)
            self.busy = True
            self.turns += 1
            self.last_active = time.time()
            self.new_session = False

    def stop(self):
        self._closing = True
        _APPROVALS.clear_session(self.session_key, worker_id=self.worker_id)
        proc = self.proc
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            if proc.poll() is None:
                _kill_pid_tree(proc.pid)
        with self._lock:
            self.busy = False
        self._cleanup_settings_override()


class _WarmSessionPool:
    """Manages persistent warm conversations across Claude and packrun threads."""

    def __init__(self):
        self._lock = threading.Lock()
        self._workers = {}
        self._reaper_started = False

    def _ensure_reaper(self):
        with self._lock:
            if self._reaper_started:
                return
            self._reaper_started = True
        threading.Thread(target=self._reaper_loop, daemon=True).start()

    def _reaper_loop(self):
        while not _SHUTDOWN_EVENT.wait(30.0):
            try:
                cfg = _read_wolfeden_config()
                ttl_min = cfg.get("warm_session_ttl_minutes", DEFAULT_WARM_IDLE_TTL_MINUTES)
                ttl_s = max(0, int(ttl_min)) * 60.0
            except (TypeError, ValueError):
                ttl_s = DEFAULT_WARM_IDLE_TTL_MINUTES * 60.0
            now = time.time()
            to_retire = []
            with self._lock:
                for key, worker in list(self._workers.items()):
                    if not worker.is_alive():
                        self._workers.pop(key, None)
                        _APPROVALS.clear_session(worker.session_key, worker_id=getattr(worker, "worker_id", None))
                    elif (
                        ttl_s > 0
                        and not worker.busy
                        and not _APPROVALS.has_pending(worker.session_key)
                        and (now - worker.last_active) > ttl_s
                    ):
                        to_retire.append(self._workers.pop(key))
            for worker in to_retire:
                worker.stop()

    def get_worker(self, session_key):
        with self._lock:
            w = self._workers.get(session_key)
            if w is None or not w.is_alive():
                self._workers.pop(session_key, None)
                return None
            return w

    def count(self):
        with self._lock:
            dead = [k for k, w in self._workers.items() if not w.is_alive()]
            for k in dead:
                self._workers.pop(k, None)
            return len(self._workers)

    def info(self, session_key):
        with self._lock:
            w = self._workers.get(session_key)
            if w is None or not w.is_alive():
                self._workers.pop(session_key, None)
                return None
            return {"busy": w.busy, "turns": w.turns, "pid": w.proc.pid, "model": w.model}

    def is_warm(self, session_key):
        return self.info(session_key) is not None

    def is_busy(self, session_key):
        inf = self.info(session_key)
        return bool(inf and inf.get("busy"))

    def _evict_worker(self, session_key, worker):
        with self._lock:
            if self._workers.get(session_key) is worker:
                self._workers.pop(session_key, None)

    def send_message(self, session_key, source, session_id, cwd, prompt_text,
                     model="", effort="", permission_mode="acceptEdits",
                     run_id="", label="", new_session=False, display_text=None,
                     auto_close_after_turn=False, clear_pending_compaction=False, sender="user"):
        self._ensure_reaper()
        eff_add_dirs = tuple(_permissions.get_effective_additional_dirs(cwd=cwd))
        eff_fp = _permissions.get_permissions_fingerprint(cwd=cwd)
        old_worker = None
        worker = None
        with self._lock:
            cur = self._workers.get(session_key)
            if cur is not None and not cur.is_alive():
                self._workers.pop(session_key, None)
                cur = None
            if cur is not None:
                if cur.busy:
                    raise RuntimeError("session is already busy")
                if not cur.matches(
                    model,
                    effort,
                    permission_mode=permission_mode,
                    add_dirs=eff_add_dirs,
                    permissions_fingerprint=eff_fp,
                ):
                    old_worker = self._workers.pop(session_key)
                else:
                    worker = cur
        if old_worker is not None:
            old_worker.stop()
        if worker is None:
            worker = _WarmWorker(
                session_key=session_key,
                source=source,
                session_id=session_id,
                cwd=cwd,
                model=model,
                effort=effort,
                permission_mode=permission_mode,
                run_id=run_id,
                label=label,
                new_session=new_session,
                auto_close_after_turn=auto_close_after_turn,
                on_evict=lambda w: self._evict_worker(session_key, w),
                add_dirs=eff_add_dirs,
                permissions_fingerprint=eff_fp,
            )
            worker.start()
            with self._lock:
                self._workers[session_key] = worker
        else:
            worker.auto_close_after_turn = bool(auto_close_after_turn)
        try:
            send_kw = {
                "display_text": display_text,
                "clear_pending_compaction": clear_pending_compaction,
            }
            if sender and sender != "user":
                send_kw["sender"] = sender
            worker.send_turn(prompt_text, **send_kw)
        except Exception:
            with self._lock:
                if self._workers.get(session_key) is worker:
                    self._workers.pop(session_key, None)
            worker.stop()
            raise
        _invalidate_sessions_cache()
        return worker

    def stop(self, session_key):
        with self._lock:
            worker = self._workers.pop(session_key, None)
        if worker is None:
            return False
        worker.stop()
        _invalidate_sessions_cache()
        return True

    def shutdown_all(self):
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for worker in workers:
            worker.stop()


_WARM_POOL = _WarmSessionPool()
atexit.register(_WARM_POOL.shutdown_all)


def _draft_handoff_brief(source, key):
    """Build a compact editable handoff brief from the current thread without spending LLM tokens."""
    meta, items, _total = _session_items(source, key, 0)
    cwd = meta.get("cwd") or ""
    branch = _git_branch_for(cwd)[1] if cwd else ""
    git_short = ""
    if cwd and pathlib.Path(cwd).is_dir():
        try:
            sub_kw = {
                "cwd": cwd,
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 4,
            }
            if os.name == "nt":
                sub_kw["creationflags"] = CREATE_NO_WINDOW
            res = subprocess.run(["git", "status", "--short"], **sub_kw)
            if res.returncode == 0 and res.stdout.strip():
                lines = res.stdout.strip().splitlines()[:12]
                git_short = "\n".join(lines)
        except (OSError, subprocess.SubprocessError):
            pass
    user_msgs = []
    last_assistant = ""
    for item in items:
        kind = item.get("kind")
        txt = str(item.get("text") or "").strip()
        if not txt:
            continue
        if kind == "user":
            user_msgs.append(_clip(txt.replace("\n", " "), 320))
        elif kind == "assistant":
            last_assistant = _clip(txt, 900)
    recent_users = user_msgs[-2:]
    parts = [
        "# Context Handoff Brief",
        "- Previous Thread: %s (%s)" % (meta.get("display_title") or meta.get("label") or meta.get("id"), meta.get("id")),
    ]
    if cwd:
        parts.append("- Working Directory: %s%s" % (cwd, (" (branch: %s)" % branch) if branch else ""))
    if recent_users:
        parts.append("\n## Recent Requests")
        for um in recent_users:
            parts.append("- %s" % um)
    if git_short:
        parts.append("\n## Working Tree (`git status --short`)\n```text\n%s\n```" % git_short)
    if last_assistant:
        parts.append("\n## Latest Status / Findings\n%s" % last_assistant)
    parts.append("\n## Next Step\nContinue cleanly from this state using fresh context. Avoid re-reading completed history.")
    stats = meta.get("stats") or {}
    return {
        "title": meta.get("display_title") or meta.get("label") or "",
        "cwd": cwd,
        "model": meta.get("model") or "",
        "source": source,
        "context_pct": stats.get("context_pct") or 0.0,
        "draft_text": "\n".join(parts),
    }


def _build_compaction_brief(source, key, note=""):
    """Build a deterministic zero-token continuity brief from turns since the latest compaction."""
    meta, items, _total = _session_items(source, key, 0)
    last_comp_idx = -1
    prior_summary = ""
    for idx, item in enumerate(items):
        if item.get("kind") == "compaction":
            last_comp_idx = idx
            prior_summary = _clip(str(item.get("summary") or "").strip(), 600)
    scan_items = items[last_comp_idx + 1:] if last_comp_idx >= 0 else items

    cwd = meta.get("cwd") or ""
    branch = _git_branch_for(cwd)[1] if cwd else ""
    git_short = ""
    if cwd and pathlib.Path(cwd).is_dir():
        try:
            sub_kw = {
                "cwd": cwd,
                "stdin": subprocess.DEVNULL,
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": 4,
            }
            if os.name == "nt":
                sub_kw["creationflags"] = CREATE_NO_WINDOW
            res = subprocess.run(["git", "status", "--short"], **sub_kw)
            if res.returncode == 0 and res.stdout.strip():
                git_short = "\n".join(res.stdout.strip().splitlines()[:12])
        except (OSError, subprocess.SubprocessError):
            pass

    user_msgs = []
    assistant_msgs = []
    for item in scan_items:
        kind = item.get("kind")
        txt = str(item.get("text") or "").strip()
        if not txt:
            continue
        if kind == "user":
            user_msgs.append(_clip(" ".join(txt.split()), 400))
        elif kind == "assistant":
            assistant_msgs.append(txt)

    recent_users = user_msgs[-4:]
    recent_assts = assistant_msgs[-3:]
    clipped_assts = []
    for i, txt in enumerate(recent_assts):
        cap = 1200 if i == len(recent_assts) - 1 else 800
        clipped_assts.append(_clip(txt, cap))

    title = meta.get("display_title") or meta.get("label") or meta.get("id") or key
    role = str(meta.get("role") or "").strip()
    parts = [
        "# Compacted Context",
        "- Thread: %s" % title,
    ]
    if role:
        parts.append("- Role: %s" % role)
    if cwd:
        parts.append("- Working Directory: %s%s" % (cwd, (" (branch: %s)" % branch) if branch else ""))
    clean_note = str(note or "").strip()
    if clean_note:
        parts.append("\n## Focus Note\n%s" % clean_note)
    if prior_summary:
        parts.append("\n## Prior Compaction Summary\n%s" % prior_summary)
    if recent_users:
        parts.append("\n## Recent User Requests")
        for um in recent_users:
            parts.append("- %s" % um)
    if git_short:
        parts.append("\n## Working Tree (`git status --short`)\n```text\n%s\n```" % git_short)
    if clipped_assts:
        parts.append("\n## Recent Progress & Findings")
        for idx_a, am in enumerate(clipped_assts):
            if idx_a == len(clipped_assts) - 1:
                parts.append("### Latest Response\n%s" % am)
            else:
                parts.append("- %s" % am)
    return _strip_nul_bytes("\n".join(parts))


def _clear_pending_compaction_summary(run_id):
    """Clear pending_compaction_summary on a harness meta file after a turn has been dispatched."""
    meta_path, _ = _find_harness_files(run_id)
    if not meta_path.is_file():
        return
    try:
        def _clear_if_set(cur):
            if not cur.get("pending_compaction_summary"):
                return None
            return {"pending_compaction_summary": None, "updated_at": _iso(_utcnow())}
        _update_harness_meta_atomic(meta_path, _clear_if_set, run_id=run_id)
    except OSError:
        pass


def _compact_harness_session(run_id, trigger="manual", note=""):
    """Rotate a harness thread's underlying model context in place while preserving thread identity."""
    with _meta_lock_for(run_id):
        meta_path, events_path = _find_harness_files(run_id)
        if not meta_path.is_file():
            raise LookupError("session not found")
        try:
            meta_dict = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise OSError("could not read session metadata: %s" % exc)
        if not isinstance(meta_dict, dict):
            raise OSError("invalid session metadata")
        canonical_id = "harness:%s" % run_id

        if _WARM_POOL.is_busy(canonical_id) or (
            meta_dict.get("status") == "running" and _pid_alive(meta_dict.get("pid"))
        ):
            raise RuntimeError("Session is currently running; wait for the turn to finish before compacting")

        enriched = _enrich_harness_entry(meta_dict, run_id)
        stats = enriched.get("stats") or {}
        prev_pct = float(stats.get("context_pct") or 0.0)
        prev_tokens = int(stats.get("context_used_tokens") or 0)
        ctx_win = int(stats.get("context_window_tokens") or 0)

        summary = _strip_nul_bytes(_build_compaction_brief("harness", run_id, note=note))

        _WARM_POOL.stop(canonical_id)

        prior_ids = [str(x) for x in (meta_dict.get("prior_session_ids") or []) if x]
        prev_sid = meta_dict.get("session_id")
        prev_agy = meta_dict.get("agy_conversation_id")
        for old_id in (prev_sid, prev_agy):
            if old_id and str(old_id) not in prior_ids:
                prior_ids.append(str(old_id))

        now = _iso(_utcnow())
        new_count = int(meta_dict.get("compaction_count") or 0) + 1
        updated_meta = _update_harness_meta_atomic(
            meta_path,
            {
                "prior_session_ids": prior_ids,
                "session_id": None,
                "agy_conversation_id": None,
                "pending_compaction_summary": summary,
                "last_compacted_at": now,
                "compaction_count": new_count,
                "updated_at": now,
            },
            run_id=run_id,
        )

        events_path.parent.mkdir(parents=True, exist_ok=True)
        comp_event = {
            "type": "harness_compaction",
            "timestamp": now,
            "trigger": str(trigger or "manual"),
            "prev_session_id": prev_sid or prev_agy or None,
            "prev_context_pct": prev_pct,
            "prev_tokens": prev_tokens,
            "prev_window": ctx_win,
            "compaction_count": new_count,
            "summary": summary,
        }
        with events_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(comp_event, ensure_ascii=False) + "\n")

        return {
            "ok": True,
            "id": canonical_id,
            "run_id": run_id,
            "mode": "in_place",
            "trigger": str(trigger or "manual"),
            "prev_context_pct": prev_pct,
            "prev_tokens": prev_tokens,
            "prev_window": ctx_win,
            "compaction_count": new_count,
            "summary": summary,
            "meta": _enrich_harness_entry(updated_meta, run_id),
        }


def _rotate_harness_thread(
    run_id,
    reason="compaction_limit",
    reason_text="",
    note="",
    sessions=None,
    trigger_recall=True,
    new_cwd=None,
    display_title=None,
    label=None,
):
    """Rotate a harness thread to a brand-new 0%-context Fresh Shift thread."""
    return _thread_rotation.rotate_harness_thread(
        run_id,
        srv=sys.modules[__name__],
        reason=reason,
        reason_text=reason_text,
        note=note,
        sessions=sessions,
        trigger_recall=trigger_recall,
        new_cwd=new_cwd,
        display_title=display_title,
        label=label,
    )


def _schedule_post_turn_auto_rotate(run_id):
    """Check post-turn Fresh Shift rotation eligibility in a daemon thread without blocking worker cleanup."""
    if DEMO_MODE or not run_id:
        return

    def _run():
        try:
            _thread_rotation.maybe_post_turn_auto_rotate(run_id, srv=sys.modules[__name__])
        except Exception:
            pass

    try:
        threading.Thread(target=_run, name="wolfeden-auto-rotate", daemon=True).start()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Parent auto-wake: notify an Alpha when a child Beta run reaches a terminal
# state, without the Alpha having to poll or block its own turn.
# ---------------------------------------------------------------------------

_CHILD_NOTIFY_TERMINAL_STATUSES = frozenset({"done", "error", "failed", "partial", "stopped", "needs_input"})
_PARENT_WAKE_SNIPPET_CAP = 600
_PARENT_WAKE_QUEUE_MAX = 50
_PARENT_WAKE_POLL_INTERVAL_SECONDS = 2.0
_PARENT_WAKE_LOCK = threading.RLock()
_PARENT_WAKE_QUEUES = {}
_PARENT_WAKE_QUEUED_KEYS = set()
_PARENT_WAKE_DRAINING = set()
_OBSERVED_RUNNING_CHILDREN = set()
_ACTIVE_PROVIDER_RUNS = set()


def _reset_parent_wake_state():
    """Clear every parent-wake collection (used by tests)."""
    with _PARENT_WAKE_LOCK:
        _PARENT_WAKE_QUEUES.clear()
        _PARENT_WAKE_QUEUED_KEYS.clear()
        _PARENT_WAKE_DRAINING.clear()
        _OBSERVED_RUNNING_CHILDREN.clear()
        _ACTIVE_PROVIDER_RUNS.clear()


def _resolve_child_parent_session(child_meta, *, sessions=None):
    """Resolve a child's explicit parent ref (parent_id / parent_session_id) to a session dict and id."""
    if not isinstance(child_meta, dict):
        return None, None
    explicit = []
    for field in ("parent_id", "parent_session_id"):
        val = child_meta.get(field)
        if isinstance(val, str) and val.strip():
            explicit.append(val.strip())
    if not explicit:
        return None, None
    if sessions is None:
        sessions = _list_sessions()
    by_id = {}
    by_alias = {}
    by_sid = {}
    for s in sessions or ():
        sid_key = str(s.get("id") or "").strip()
        if not sid_key:
            continue
        by_id[sid_key] = s
        for aid in (s.get("alias_ids") or ()):
            if aid:
                aid_str = str(aid).strip()
                if aid_str and aid_str not in by_alias:
                    by_alias[aid_str] = s
        if not s.get("is_subagent"):
            prefer = s.get("source") == "harness"
            for cand_sid in (s.get("session_id"), s.get("agy_conversation_id"), *(s.get("prior_session_ids") or ())):
                if not cand_sid:
                    continue
                cand_key = str(cand_sid).strip()
                if not cand_key:
                    continue
                if prefer or cand_key not in by_sid:
                    by_sid[cand_key] = s

    def _lookup_sid(val):
        if not val:
            return None
        key = str(val).strip()
        found = by_sid.get(key)
        if found is None and key.startswith("local_") and len(key) > 6:
            found = by_sid.get(key[6:])
        return found

    for ref in explicit:
        target = by_id.get(ref) or by_alias.get(ref) or _lookup_sid(ref)
        if target is None and (ref.startswith("claude:") or ref.startswith("antigravity:")):
            target = _lookup_sid(ref.split(":", 1)[1])
        if target is not None:
            return target, str(target.get("id") or "").strip()
    return None, None


def _is_parent_archived(parent_meta, *, cfg=None):
    """True when the parent session is archived (flag or archived_ids list)."""
    if not isinstance(parent_meta, dict):
        return True
    cfg_obj = cfg if cfg is not None else _read_wolfeden_config()
    archived_set = set(_clean_archived_ids((cfg_obj or {}).get("archived_ids")))
    if bool(parent_meta.get("archived")):
        return True
    pid = str(parent_meta.get("id") or "").strip()
    if pid and pid in archived_set:
        return True
    for aid in (parent_meta.get("alias_ids") or ()):
        if str(aid).strip() in archived_set:
            return True
    return False


def _should_notify_parent(child_meta, parent_meta, *, cfg=None):
    """Return (allowed, reason) for whether a finished child should wake its parent."""
    if not isinstance(child_meta, dict):
        return False, "child_missing"
    opt = child_meta.get("notify_parent_on_done")
    if opt is False:
        return False, "opted_out"
    if str(child_meta.get("last_turn_sender") or "").strip().lower() == "beta_callback":
        return False, "callback_loop_guard"
    if child_meta.get("triggered_by_callback") is True:
        return False, "callback_loop_guard"
    if not isinstance(parent_meta, dict) or not parent_meta.get("id"):
        return False, "parent_missing"
    run_id = str(child_meta.get("run_id") or "").strip()
    child_id = str(child_meta.get("id") or ("harness:%s" % run_id if run_id else "")).strip()
    parent_id = str(parent_meta.get("id") or "").strip()
    if child_id and parent_id == child_id:
        return False, "self_parent"
    if str(parent_meta.get("source") or "").strip().lower() == "antigravity":
        return False, "parent_read_only"
    if _is_parent_archived(parent_meta, cfg=cfg):
        return False, "parent_archived"
    parent_role = str(parent_meta.get("role") or "").strip().lower()
    if parent_role != "alpha" and opt is not True:
        return False, "parent_not_alpha"
    return True, "ok"


def _format_duration_compact(child_meta):
    """Compact human duration for a finished child run ("12.4s" / "3m 07s" / "unknown")."""
    if not isinstance(child_meta, dict):
        return "unknown"
    dur = child_meta.get("duration_s")
    sec = None
    if isinstance(dur, (int, float)) and not isinstance(dur, bool) and dur >= 0:
        sec = float(dur)
    else:
        started = _parse_ts(child_meta.get("started_at"))
        finished = _parse_ts(child_meta.get("finished_at"))
        if started is not None and finished is not None:
            sec = (finished - started).total_seconds()
    if sec is None or sec < 0:
        return "unknown"
    if sec < 60:
        return "%.1fs" % sec
    return "%dm %02ds" % (int(sec // 60), int(sec % 60))


def _format_beta_completed_callback(child_meta, *, status_override=None, cfg=None):
    """Build the structured `[Beta Completed]` callback text for a finished child run."""
    child_meta = child_meta if isinstance(child_meta, dict) else {}
    run_id = str(child_meta.get("run_id") or "").strip()
    child_id = str(child_meta.get("id") or ("harness:%s" % run_id)).strip()
    label = " ".join(str(child_meta.get("label") or child_meta.get("display_title") or run_id or child_id).split())
    status = str(status_override or child_meta.get("status") or "done").strip().lower()
    duration_str = _format_duration_compact(child_meta)
    cfg_obj = cfg if cfg is not None else _read_wolfeden_config()
    preview_text = ""
    try:
        preview = _resolve_preview_for_session(child_meta, _clean_status_previews((cfg_obj or {}).get("status_previews")))
        if isinstance(preview, dict):
            p_kind = str(preview.get("kind") or "").strip()
            p_text = _clip(" ".join(str(preview.get("text") or "").split()), 240)
            if p_text:
                preview_text = ("[%s] %s" % (p_kind, p_text)) if p_kind else p_text
        elif preview:
            preview_text = _clip(" ".join(str(preview).split()), 240)
    except Exception:
        preview_text = ""
    snippet = str(child_meta.get("last_assistant_snippet") or "").strip()
    if not snippet and run_id:
        try:
            _, events_path = _find_harness_files(run_id)
            snippet = str(_harness_last_assistant_snippet(events_path) or "").strip()
        except Exception:
            snippet = ""
    snippet = _clip(" ".join(snippet.split()), _PARENT_WAKE_SNIPPET_CAP)
    lines = [
        "[Beta Completed]",
        "- Beta: %s (%s)" % (label, child_id),
        "- Status: %s" % status,
        "- Duration: %s" % duration_str,
    ]
    if preview_text and preview_text != snippet:
        lines.append("- Preview: %s" % preview_text)
    lines.append("- Summary: %s" % (snippet or "(no output captured)"))
    return "\n".join(lines)


def _is_session_busy(session_id, session_meta=None):
    """True when the given session currently has a turn in flight."""
    sid = str(session_id or "").strip()
    if not sid:
        return False
    try:
        if _WARM_POOL.is_busy(sid):
            return True
    except Exception:
        pass
    with _PARENT_WAKE_LOCK:
        if sid in _ACTIVE_PROVIDER_RUNS:
            return True
    if sid.startswith("harness:"):
        rid = sid.split(":", 1)[1]
        try:
            meta_path, events_path = _find_harness_files(rid)
            if meta_path.is_file():
                try:
                    raw = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raw = {}
                if isinstance(raw, dict):
                    if _reconcile_harness_status(raw, events_path, canonical_id=sid) == "running":
                        return True
                    if str(raw.get("status") or "").strip().lower() == "running" and raw.get("pid") is None:
                        # Spawn grace for brand-new runs with no pid yet, but only while
                        # there is no terminal evidence anywhere (ghost-safe).
                        if (not _harness_has_finished_at(raw)
                                and not _harness_has_exit_code(raw)
                                and not _harness_has_terminal_usage(raw)
                                and _harness_last_turn_result(events_path)[0] is None):
                            upd_dt = _parse_ts(raw.get("updated_at") or raw.get("started_at"))
                            if upd_dt is not None and (_utcnow() - upd_dt).total_seconds() < 15.0:
                                return True
        except Exception:
            pass
        if isinstance(session_meta, dict) and _reconcile_harness_status(session_meta, canonical_id=sid) == "running":
            return True
    if sid.startswith("claude:"):
        try:
            if _claude_active_pid(sid):
                return True
        except Exception:
            pass
        if isinstance(session_meta, dict) and session_meta.get("status") == "running":
            return True
    return False


def _deliver_parent_callback_to_thread(parent_id, message_text, *, sender="beta_callback"):
    """Deliver a callback message into the parent session; raise RuntimeError when the parent is busy."""
    source, key = _decode_session_id(parent_id)
    if not source or not key:
        return False, "bad_session_id"
    if str(source).strip().lower() == "antigravity":
        return False, "parent_read_only"
    cfg = _read_wolfeden_config()
    sessions = _list_sessions()
    meta = None
    for s in sessions or ():
        if str(s.get("id") or "").strip() == str(parent_id).strip():
            meta = s
            break
    if meta is None:
        return False, "parent_missing"
    cwd = str(meta.get("cwd") or "").strip()
    if not cwd or not pathlib.Path(cwd).is_dir():
        return False, "parent_cwd_missing"
    if _is_parent_archived(meta, cfg=cfg):
        return False, "parent_archived"
    if _is_session_busy(parent_id, meta):
        raise RuntimeError("parent session is busy")
    warm_on = bool((cfg or {}).get("warm_sessions_enabled", DEFAULT_WARM_SESSIONS_ENABLED))
    if source == "harness":
        model = str(meta.get("model") or "")
        if not _is_valid_run_model(model):
            model = "deepseek"
        effort = str(meta.get("effort") or "")
        permission_mode = str(meta.get("permission_mode") or "acceptEdits")
        effective_mode = permission_mode if permission_mode in ALLOWED_PERMISSION_MODES else "acceptEdits"
        routing_policy = _providers.sanitize_routing_policy((cfg or {}).get("routing_policy"))
        route = _providers.resolve_execution_route(model, routing_policy=routing_policy)
        eff_model = route.get("effective_model") or model
        session_id = meta.get("session_id")
        use_new_sid = not (session_id and _providers.is_valid_uuid(session_id))
        if use_new_sid:
            session_id = str(uuid.uuid4())
        meta_path, _ = _find_harness_files(key)
        try:
            raw_disk = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
        except (OSError, ValueError):
            raw_disk = {}
        if not isinstance(raw_disk, dict):
            raw_disk = {}
        pend = str(raw_disk.get("pending_compaction_summary") or "").strip()
        display_to_record = message_text
        send_text = message_text
        if pend:
            intro = (
                "Context was just compacted/rotated. Summary of the work so far:\n%s\n\n"
                "Continue from here with the message below.\n\n" % pend
            )
            send_text = intro + message_text
            send_text = _thread_rotation.inject_session_start_context(
                send_text,
                cwd=cwd,
                project_id=str(raw_disk.get("project_id") or meta.get("project_id") or ""),
                thread_id="harness:%s" % key,
                srv=sys.modules[__name__],
            )
            display_to_record = message_text
            use_new_sid = True
            session_id = str(uuid.uuid4())
        _update_harness_meta_atomic(meta_path, {
            "last_turn_sender": sender,
            "triggered_by_callback": (sender in ("beta_callback", "council_summary", "mention_consult")),
            "notify_armed": False,
        }, run_id=key)
        if route.get("transport") == "agy_cli":
            existing_agy_cid = None if pend else meta.get("agy_conversation_id")
            _spawn_agy_run_thread(
                key,
                eff_model,
                cwd,
                send_text,
                effort=effort,
                permission_mode=effective_mode,
                display_text=display_to_record,
                existing_conversation_id=existing_agy_cid,
                sender=sender,
            )
            if pend:
                _update_harness_meta_atomic(meta_path, {"pending_compaction_summary": None}, run_id=key)
            return True, ""
        if warm_on or use_new_sid:
            try:
                _WARM_POOL.send_message(
                    "harness:%s" % key,
                    "harness",
                    session_id,
                    cwd,
                    send_text,
                    model=eff_model,
                    effort=effort,
                    permission_mode=effective_mode,
                    run_id=key,
                    label=str(meta.get("label") or ""),
                    new_session=use_new_sid,
                    display_text=display_to_record,
                    auto_close_after_turn=(not warm_on),
                    clear_pending_compaction=bool(pend),
                    sender=sender,
                )
                return True, ""
            except OSError:
                if use_new_sid:
                    raise
        task_file = _write_temp_text(send_text)
        try:
            proc = _launch_worker(
                eff_model,
                cwd,
                effective_mode,
                key,
                str(meta.get("label") or ""),
                task_file,
                resume_session_id=(session_id or ""),
                effort=effort,
                role=str(meta.get("role") or ""),
                parent_session_id="",
                sender=sender,
            )
        except OSError:
            try:
                os.unlink(task_file)
            except OSError:
                pass
            raise
        raw_proc_pid = getattr(proc, "pid", None)
        safe_proc_pid = raw_proc_pid if isinstance(raw_proc_pid, int) and not isinstance(raw_proc_pid, bool) else None
        now_cb = _iso(_utcnow())
        _update_harness_meta_atomic(meta_path, {
            "status": "running",
            "pid": safe_proc_pid,
            "finished_at": None,
            # Clear stale turn-end evidence and stamp turn_started_at so a cold
            # follow-up turn is never read as a ghost before its first event lands.
            "exit_code": None,
            "turn_started_at": now_cb,
            "updated_at": now_cb,
        }, run_id=key)
        return True, ""
    if source == "claude":
        session_id = str(meta.get("session_id") or "").strip()
        if not session_id or not _ID_RE.match(session_id):
            return False, "parent_session_id_missing"
        model = str(meta.get("model") or "")
        effort = str(meta.get("effort") or "")
        permission_mode = str(meta.get("permission_mode") or "acceptEdits")
        if permission_mode not in ALLOWED_PERMISSION_MODES:
            permission_mode = "acceptEdits"
        if warm_on:
            try:
                _WARM_POOL.send_message(
                    meta["id"],
                    "claude",
                    session_id,
                    cwd,
                    message_text,
                    model=model,
                    effort=effort,
                    permission_mode=permission_mode,
                    label=str(meta.get("label") or ""),
                    sender=sender,
                )
                return True, ""
            except OSError:
                pass
        task_file = _write_temp_text(message_text)
        try:
            proc = _spawn_claude_reply(
                session_id,
                cwd,
                task_file,
                model=model,
                effort=effort,
                permission_mode=permission_mode,
                thread_id=meta["id"],
            )
        except OSError:
            try:
                os.unlink(task_file)
            except OSError:
                pass
            raise
        try:
            _ACTIVE_CLAUDE_PROCS[meta["id"]] = proc.pid
        except Exception:
            pass
        return True, ""
    return False, "unsupported_source"


def _enqueue_parent_callback(parent_id, item, *, attempt_drain=True):
    """Queue a callback for a parent session, de-duplicated on (parent, child, turn, finished_at)."""
    pid = str(parent_id or "").strip()
    if not pid or not isinstance(item, dict):
        return {"queued": 0, "drained": 0, "reason": "bad_args"}
    dedup_key = (pid, item.get("child_id"), item.get("turn_seq"), item.get("finished_at"))
    with _PARENT_WAKE_LOCK:
        if dedup_key in _PARENT_WAKE_QUEUED_KEYS:
            q = _PARENT_WAKE_QUEUES.get(pid)
            return {"queued": len(q) if q is not None else 0, "drained": 0, "reason": "duplicate"}
        q = _PARENT_WAKE_QUEUES.get(pid)
        if q is None:
            q = collections.deque()
            _PARENT_WAKE_QUEUES[pid] = q
        q.append(item)
        _PARENT_WAKE_QUEUED_KEYS.add(dedup_key)
        while len(q) > _PARENT_WAKE_QUEUE_MAX:
            evicted = q.popleft()
            _PARENT_WAKE_QUEUED_KEYS.discard(
                (pid, evicted.get("child_id"), evicted.get("turn_seq"), evicted.get("finished_at"))
            )
        queued = len(q)
    if attempt_drain:
        return _drain_parent_callback_queue(pid)
    return {"queued": queued, "drained": 0, "reason": "queued"}


def _drain_parent_callback_queue(parent_id):
    """Deliver the next queued callback to its parent, re-queueing if the parent turns out busy."""
    pid = str(parent_id or "").strip()
    if not pid:
        return {"drained": 0, "queued": 0}
    with _PARENT_WAKE_LOCK:
        q = _PARENT_WAKE_QUEUES.get(pid)
        if q is None or not q:
            return {"drained": 0, "queued": 0}
        if pid in _PARENT_WAKE_DRAINING:
            return {"drained": 0, "queued": len(q), "reason": "already_draining"}
        if _is_session_busy(pid):
            return {"drained": 0, "queued": len(q), "reason": "parent_busy"}
        item = q.popleft()
        dedup_key = (pid, item.get("child_id"), item.get("turn_seq"), item.get("finished_at"))
        _PARENT_WAKE_QUEUED_KEYS.discard(dedup_key)
        _PARENT_WAKE_DRAINING.add(pid)
    requeue = False
    delivered_ok = False
    try:
        res_ok, _res_err = _deliver_parent_callback_to_thread(
            pid, item.get("message") or "", sender=item.get("sender") or "beta_callback"
        )
        delivered_ok = bool(res_ok)
        if delivered_ok:
            waiter_tid = str(item.get("register_idle_waiter_for") or "").strip()
            if waiter_tid and waiter_tid != pid:
                try:
                    _session_ops.register_idle_waiter(
                        pid,
                        waiter_tid,
                        caller_thread_id=str(item.get("caller_thread_id") or "").strip(),
                        turn_seq=0,
                    )
                except Exception:
                    pass
    except RuntimeError:
        requeue = True
    except Exception:
        requeue = False
    finally:
        with _PARENT_WAKE_LOCK:
            if requeue:
                q = _PARENT_WAKE_QUEUES.get(pid)
                if q is None:
                    q = collections.deque()
                    _PARENT_WAKE_QUEUES[pid] = q
                q.appendleft(item)
                _PARENT_WAKE_QUEUED_KEYS.add(dedup_key)
            _PARENT_WAKE_DRAINING.discard(pid)
            cur = _PARENT_WAKE_QUEUES.get(pid)
            if cur is not None and not cur:
                _PARENT_WAKE_QUEUES.pop(pid, None)
            queued = len(_PARENT_WAKE_QUEUES.get(pid) or ())
    if requeue:
        return {"drained": 0, "queued": queued, "reason": "parent_busy"}
    return {"drained": 1 if delivered_ok else 0, "queued": queued}


def _maybe_notify_parent_on_child_done(run_id, *, observed_running=False):
    """Notify a child run's parent once per finished turn (dedup + opt-out + loop-guarded)."""
    if DEMO_MODE or not run_id:
        return {"notified": False, "reason": "disabled"}
    rid = str(run_id).strip()
    meta_path, events_path = _find_harness_files(rid)
    if not meta_path.is_file():
        return {"notified": False, "reason": "missing_meta"}
    parent_id = ""
    stamped_fin_at = ""
    message_text = ""
    status = ""
    turn_seq = 0
    with _meta_lock_for(rid):
        try:
            raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw_meta = {}
        if not isinstance(raw_meta, dict):
            return {"notified": False, "reason": "missing_meta"}
        status = str(raw_meta.get("status") or "").strip().lower()
        if status not in _CHILD_NOTIFY_TERMINAL_STATUSES:
            return {"notified": False, "reason": "not_terminal"}
        turn_seq = int(raw_meta.get("turn_seq") or 0)
        fin_at = str(raw_meta.get("finished_at") or "").strip()
        if turn_seq > 0 and raw_meta.get("notified_turn_seq") == turn_seq:
            return {"notified": False, "reason": "duplicate"}
        if fin_at and raw_meta.get("last_notified_finished_at") == fin_at:
            return {"notified": False, "reason": "duplicate"}
        if turn_seq == 0 and not fin_at and raw_meta.get("last_notified_finished_at"):
            return {"notified": False, "reason": "duplicate"}
        if raw_meta.get("notify_parent_on_done") is False:
            if raw_meta.get("notify_armed"):
                _update_harness_meta_atomic(meta_path, {"notify_armed": False}, run_id=rid)
            return {"notified": False, "reason": "opted_out"}
        if str(raw_meta.get("last_turn_sender") or "").strip().lower() == "beta_callback" or raw_meta.get("triggered_by_callback") is True:
            if raw_meta.get("notify_armed"):
                _update_harness_meta_atomic(meta_path, {"notify_armed": False}, run_id=rid)
            return {"notified": False, "reason": "callback_loop_guard"}
        if not raw_meta.get("notify_armed") and not observed_running:
            return {"notified": False, "reason": "not_armed"}
        cfg = _read_wolfeden_config()
        enriched_child = _enrich_harness_entry(raw_meta, rid)
        child_for_check = dict(enriched_child) if isinstance(enriched_child, dict) else dict(raw_meta)
        child_for_check["run_id"] = rid
        for field in ("parent_id", "parent_session_id", "notify_parent_on_done",
                      "last_turn_sender", "triggered_by_callback"):
            if field in raw_meta:
                child_for_check[field] = raw_meta.get(field)
        parent_meta, parent_id = _resolve_child_parent_session(child_for_check)
        allowed, reason = _should_notify_parent(child_for_check, parent_meta, cfg=cfg)
        if not allowed:
            _update_harness_meta_atomic(meta_path, {"notify_armed": False}, run_id=rid)
            return {"notified": False, "reason": reason}
        message_text = _format_beta_completed_callback(child_for_check, status_override=status, cfg=cfg)
        stamped_fin_at = fin_at or _iso(_utcnow())
        _update_harness_meta_atomic(meta_path, {
            "notified_turn_seq": turn_seq,
            "last_notified_finished_at": stamped_fin_at,
            "notify_armed": False,
            "last_notified_parent_id": parent_id,
        }, run_id=rid)
    item = {
        "child_id": "harness:%s" % rid,
        "parent_id": parent_id,
        "turn_seq": turn_seq,
        "finished_at": stamped_fin_at,
        "message": message_text,
        "sender": "beta_callback",
        "status": status,
    }
    qres = _enqueue_parent_callback(parent_id, item, attempt_drain=True)
    return {
        "notified": True,
        "parent_id": parent_id,
        "delivered": bool(qres.get("drained")),
        "queued": int(qres.get("queued") or 0),
        "message": message_text,
    }


def _schedule_child_done_notification(run_id, *, observed_running=False):
    """Fire the child-done notification on a daemon thread so callers never block."""
    if DEMO_MODE or not run_id:
        return
    meta_path, _ = _find_harness_files(run_id)
    if not meta_path.is_file():
        return
    try:
        quick_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(quick_meta, dict):
        return
    if quick_meta.get("notify_parent_on_done") is False:
        return
    if not (quick_meta.get("parent_id") or quick_meta.get("parent_session_id")):
        return

    def _run():
        try:
            _maybe_notify_parent_on_child_done(run_id, observed_running=observed_running)
        except Exception:
            pass

    try:
        threading.Thread(target=_run, name="wolfeden-child-notify", daemon=True).start()
    except Exception:
        pass


def _schedule_parent_queue_drain(session_key):
    """Drain a session's pending callback queue on a daemon thread."""
    if DEMO_MODE or not session_key:
        return
    with _PARENT_WAKE_LOCK:
        if not _PARENT_WAKE_QUEUES.get(str(session_key).strip()):
            return

    def _run():
        try:
            _drain_parent_callback_queue(session_key)
        except Exception:
            pass

    try:
        threading.Thread(target=_run, name="wolfeden-parent-drain", daemon=True).start()
    except Exception:
        pass


def _scan_child_completions_and_drain_once():
    """Detect stale "running" children and terminal children, then drain pending parent callbacks."""
    if DEMO_MODE:
        return
    for rdir in _all_runs_dirs():
        try:
            meta_files = list(rdir.glob("*.meta.json"))
        except OSError:
            continue
        for meta_path in meta_files:
            run_id = meta_path.name[:-len(".meta.json")]
            if not run_id:
                continue
            try:
                raw = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            status = str(raw.get("status") or "").strip().lower()
            cid = "harness:%s" % run_id
            if status == "running":
                try:
                    warm_info = _WARM_POOL.info(cid)
                except Exception:
                    warm_info = None
                try:
                    _mp, events_path = _find_harness_files(run_id)
                except Exception:
                    events_path = None
                reconciled = _reconcile_harness_status(raw, events_path, canonical_id=cid, warm_info=warm_info)
                if reconciled == "running":
                    with _PARENT_WAKE_LOCK:
                        _OBSERVED_RUNNING_CHILDREN.add(run_id)
                    continue
                with _PARENT_WAKE_LOCK:
                    was_observed = run_id in _OBSERVED_RUNNING_CHILDREN
                    _OBSERVED_RUNNING_CHILDREN.discard(run_id)
                # Heal ghosts to their inferred terminal status even when nobody watched
                # them start; a bare "stopped" (no evidence at all) keeps the old
                # watch-or-armed rule so unwatched dead runs are not rewritten silently.
                if not (was_observed or raw.get("notify_armed") or reconciled in ("done", "error", "partial")):
                    continue
                now_iso = _iso(_utcnow())
                finished_iso = str(raw.get("finished_at") or "").strip() or now_iso
                try:
                    _update_harness_meta_atomic(meta_path, {
                        "status": reconciled,
                        "finished_at": finished_iso,
                        "updated_at": now_iso,
                    }, run_id=run_id)
                except OSError:
                    pass
                if was_observed or raw.get("notify_armed"):
                    try:
                        _maybe_notify_parent_on_child_done(run_id, observed_running=True)
                    except Exception:
                        pass
            elif status in _CHILD_NOTIFY_TERMINAL_STATUSES:
                with _PARENT_WAKE_LOCK:
                    was_running = run_id in _OBSERVED_RUNNING_CHILDREN
                    _OBSERVED_RUNNING_CHILDREN.discard(run_id)
                if was_running or raw.get("notify_armed"):
                    try:
                        _maybe_notify_parent_on_child_done(run_id, observed_running=was_running)
                    except Exception:
                        pass
    try:
        _session_ops.poll_idle_waiters(srv=sys.modules[__name__])
    except Exception:
        pass
    with _PARENT_WAKE_LOCK:
        parent_keys = list(_PARENT_WAKE_QUEUES.keys())
    for pid in parent_keys:
        try:
            _drain_parent_callback_queue(pid)
        except Exception:
            pass


def _parent_wake_watcher_loop():
    """Background poll: catch children whose process died without writing a terminal status."""
    while not _SHUTDOWN_EVENT.wait(_PARENT_WAKE_POLL_INTERVAL_SECONDS):
        try:
            _scan_child_completions_and_drain_once()
        except Exception:
            pass


def _start_parent_wake_watcher_thread():
    """Start the parent-wake watcher daemon thread once."""
    if DEMO_MODE:
        return
    try:
        threading.Thread(target=_parent_wake_watcher_loop, name="wolfeden-parent-wake", daemon=True).start()
    except Exception:
        pass


def _draft_council_context(cwd="", project_id="", session_ids=None, max_chars=8000, include_git=True, include_peers=True):
    """Build a zero-token starting context snapshot for a new Council from project, git, and threads."""
    raw_cwd = str(cwd or "").strip()
    clean_cwd = str(pathlib.Path(raw_cwd).expanduser()) if raw_cwd else ""
    clean_pid = str(project_id or "").strip()
    raw_sids = session_ids
    if isinstance(raw_sids, str):
        raw_sids = [raw_sids]
    sids = []
    if isinstance(raw_sids, (list, tuple)):
        for item in raw_sids:
            val = str(item or "").strip()
            if val and val not in sids:
                sids.append(val)
    sids = sids[:3]

    sections = []
    sources = []

    st_proj = None
    proj_obj = None
    if clean_pid:
        try:
            st_proj = _projects.load_projects_state()
            proj_obj = next((p for p in (st_proj.get("projects") or []) if p.get("id") == clean_pid), None)
        except Exception:
            proj_obj = None
    if proj_obj:
        p_lines = ["## Project: %s" % (proj_obj.get("name") or clean_pid)]
        if proj_obj.get("status"):
            p_lines.append("- Status: %s" % proj_obj["status"])
        if proj_obj.get("description"):
            p_lines.append("- Description: %s" % _clip(str(proj_obj["description"]).strip(), 500))
        if proj_obj.get("cwd"):
            p_lines.append("- Project Directory: %s" % proj_obj["cwd"])
            if not clean_cwd:
                clean_cwd = str(pathlib.Path(str(proj_obj["cwd"]).strip()).expanduser())
        sections.append("\n".join(p_lines))
        sources.append("project:%s" % " ".join(str(proj_obj.get("name") or clean_pid).split()))

    attached_blocks = []
    for sid in sids:
        try:
            src, key = _decode_session_id(sid)
            meta, items, _total = _session_items(src, key, 0)
        except Exception:
            continue
        t_title = " ".join(str(meta.get("display_title") or meta.get("label") or sid).split())
        t_cwd = str(meta.get("cwd") or "").strip()
        if not clean_cwd and t_cwd:
            clean_cwd = str(pathlib.Path(t_cwd).expanduser())
        t_model = meta.get("resolved_model") or meta.get("model") or ""
        t_status = meta.get("status") or ""
        user_msgs = []
        last_asst = ""
        for item in items:
            kind = item.get("kind")
            txt = str(item.get("text") or "").strip()
            if not txt:
                continue
            if kind == "user":
                user_msgs.append(_clip(txt.replace("\n", " "), 300))
            elif kind == "assistant":
                last_asst = _clip(txt, 850)
        t_lines = ["### Thread: %s (%s)" % (t_title, sid)]
        meta_bits = []
        if t_model:
            meta_bits.append("model: %s" % t_model)
        if t_status:
            meta_bits.append("status: %s" % t_status)
        if t_cwd:
            meta_bits.append("cwd: %s" % t_cwd)
        if meta_bits:
            t_lines.append("- " + " | ".join(meta_bits))
        if user_msgs:
            t_lines.append("- Recent requests:")
            for um in user_msgs[-2:]:
                t_lines.append("  - %s" % um)
        if last_asst:
            t_lines.append("- Latest findings / status:\n%s" % last_asst)
        attached_blocks.append("\n".join(t_lines))
        sources.append("thread:%s" % _clip(t_title, 48))

    if not clean_cwd:
        clean_cwd = _get_default_cwd()

    def _fenced(body):
        fence = "~~~~" if "```" in body else "```"
        return "%stext\n%s\n%s" % (fence, body, fence)

    if include_git and clean_cwd and pathlib.Path(clean_cwd).is_dir():
        ws_lines = ["## Workspace"]
        branch = _git_branch_for(clean_cwd)[1]
        ws_lines.append("- Directory: %s%s" % (clean_cwd, (" (branch: %s)" % branch) if branch else ""))
        sub_kw = {
            "cwd": clean_cwd,
            "stdin": subprocess.DEVNULL,
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 4,
        }
        if os.name == "nt":
            sub_kw["creationflags"] = CREATE_NO_WINDOW
        git_status_txt = ""
        git_log_txt = ""
        try:
            res_st = subprocess.run(["git", "status", "--short"], **sub_kw)
            if res_st.returncode == 0:
                raw_lines = [ln for ln in res_st.stdout.splitlines() if ln.strip()]
                if raw_lines:
                    shown = raw_lines[:15]
                    if len(raw_lines) > 15:
                        shown.append("... (+%d more)" % (len(raw_lines) - 15))
                    git_status_txt = "\n".join(shown)
                else:
                    git_status_txt = "(clean)"
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            res_log = subprocess.run(["git", "log", "--oneline", "-5"], **sub_kw)
            if res_log.returncode == 0 and res_log.stdout.strip():
                git_log_txt = "\n".join(res_log.stdout.strip().splitlines()[:5])
        except (OSError, subprocess.SubprocessError):
            pass
        if git_status_txt:
            ws_lines.append("- Working tree (`git status --short`):\n%s" % _fenced(git_status_txt))
        if git_log_txt:
            ws_lines.append("- Recent commits:\n%s" % _fenced(git_log_txt))
        sections.append("\n".join(ws_lines))
        sources.append("workspace:%s" % (branch or pathlib.Path(clean_cwd).name or clean_cwd))
    elif clean_cwd:
        sections.append("## Workspace\n- Directory: %s" % clean_cwd)

    if attached_blocks:
        sections.append("## Attached Thread Context\n" + "\n\n".join(attached_blocks))

    if include_peers:
        try:
            cfg = _read_wolfeden_config()
            archived = set(_clean_archived_ids(cfg.get("archived_ids")))
            if st_proj is None:
                st_proj = _projects.load_projects_state()
            thread_proj = (st_proj or {}).get("thread_projects") or {}
            norm_cwd = clean_cwd.replace("\\", "/").rstrip("/").lower() if clean_cwd else ""
            peer_lines = []
            for s in _list_sessions():
                sid = s.get("id") or ""
                if not sid or sid in sids or sid in archived or s.get("is_subagent"):
                    continue
                matches = False
                if clean_pid and thread_proj.get(sid) == clean_pid:
                    matches = True
                elif norm_cwd:
                    scwd = str(s.get("cwd") or "").replace("\\", "/").rstrip("/").lower()
                    if scwd and (scwd == norm_cwd or scwd.startswith(norm_cwd + "/")):
                        matches = True
                if not matches:
                    continue
                title = " ".join(str(s.get("display_title") or s.get("label") or sid).split())
                status = s.get("status") or "idle"
                role = s.get("role") or ""
                peer_lines.append("- %s [%s%s]" % (title, status, (", " + role) if role else ""))
                if len(peer_lines) >= 6:
                    break
            if peer_lines:
                sections.append("## Other Active / Recent Threads Here\n" + "\n".join(peer_lines))
        except Exception:
            pass

    text = "\n\n".join(sections).strip()
    if max_chars and len(text) > max_chars:
        if max_chars > 32:
            text = text[: max_chars - 24].rstrip() + "\n... (context truncated)"
        else:
            text = text[:max_chars]
    return {
        "context": text,
        "sources": sources,
        "cwd": clean_cwd,
        "project_id": clean_pid,
    }


def _execute_handoff(source, key, payload, *, sessions=None):
    """Spawn a fresh managed harness session seeded with an edited handoff brief and optionally archive old.

    ``sessions`` optionally supplies an already-resolved session list; when non-empty
    it drives the archived-ids garbage collection for the archive-old write.
    """
    if not isinstance(payload, dict):
        raise ValueError("JSON object expected")
    meta, _items, _total = _session_items(source, key, 0)
    cwd = meta.get("cwd") or ""
    if not cwd or not pathlib.Path(cwd).is_dir():
        raise RuntimeError("working directory no longer exists")
    summary = str(payload.get("summary") or "").strip()
    if not summary:
        raise ValueError("handoff summary is required")
    target_model = str(payload.get("target_model") or "").strip()
    if not target_model:
        if source == "harness" and _is_valid_run_model(meta.get("model")):
            target_model = meta["model"]
        else:
            target_model = "claude-opus"
    alias_norm = {
        "claude": "claude-opus",
        "opus": "claude-opus",
        "sonnet": "claude-sonnet",
        "fable": "claude-fable",
        "haiku": "claude-sonnet",
        "claude-haiku": "claude-sonnet",
    }
    target_model = alias_norm.get(target_model.lower(), target_model)
    if not _is_valid_run_model(target_model):
        raise ValueError("invalid target_model")
    label = str(payload.get("label") or "").strip()
    if not label:
        base_title = _strip_cont_suffix(meta.get("display_title") or meta.get("label") or "Session") or "Session"
        label = "%s (cont.)" % base_title[:48]
    archive_old = bool(payload.get("archive_old", False))

    sg_now = _compute_spend_guard()
    prompt_body = summary
    if sg_now.get("effective_low_spend") and sg_now.get("maintenance_mode") and _MAINTENANCE_NOTICE not in prompt_body:
        prompt_body = _MAINTENANCE_NOTICE + "\n\n" + prompt_body

    cfg = _read_wolfeden_config()
    warm_on = bool(cfg.get("warm_sessions_enabled", DEFAULT_WARM_SESSIONS_ENABLED))

    mode = str(payload.get("permission_mode") or meta.get("permission_mode") or "acceptEdits")
    if mode not in ALLOWED_PERMISSION_MODES:
        mode = "acceptEdits"
    role_val = meta.get("role") or "pup"
    effort_val = str(meta.get("effort") or "").strip()
    parent_id = meta.get("parent_id")
    parent_session_id = meta.get("parent_session_id")
    target_pack = _providers.session_pack_id({"model": target_model})
    src_pack = meta.get("pack_id")
    src_model_pack = _providers.session_pack_id({"model": meta.get("model")}) if meta.get("model") else None
    if target_pack and target_pack != src_model_pack:
        pack_id = target_pack
    else:
        pack_id = src_pack or target_pack
    new_run_id = _new_run_id()
    now = _iso(_utcnow())
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    seed_meta = {
        "run_id": new_run_id,
        "label": label,
        "model": target_model,
        "resolved_model": _HARNESS_MODEL_MAP.get(target_model, target_model),
        "cwd": cwd,
        "permission_mode": mode,
        "effort": effort_val or None,
        "parent_id": parent_id,
        "parent_session_id": parent_session_id,
        "pack_id": pack_id,
        "role": role_val,
        "sender": "user",
        "handoff_from": meta["id"],
        "status": "running",
        "pid": None,
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "exit_code": None,
        "duration_s": None,
        "session_id": None,
        "usage": None,
    }
    (RUNS_DIR / ("%s.meta.json" % new_run_id)).write_text(json.dumps(seed_meta, indent=2) + "\n", encoding="utf-8", newline="\n")
    canonical_new = "harness:%s" % new_run_id

    if target_model.startswith(("antigravity-", "codex-")):
        _spawn_provider_run_thread(
            new_run_id,
            target_model,
            cwd,
            prompt_body,
            effort=effort_val,
            permission_mode=mode,
            meta_updates={"pack_id": pack_id},
        )
        result = {"ok": True, "id": canonical_new, "run_id": new_run_id, "handoff_from": meta["id"], "warm": False}
    else:
        started_warm = False
        if warm_on:
            try:
                _WARM_POOL.send_message(
                    session_key=canonical_new,
                    source="harness",
                    session_id=None,
                    cwd=cwd,
                    prompt_text=prompt_body,
                    model=target_model,
                    effort=effort_val,
                    permission_mode=mode,
                    run_id=new_run_id,
                    label=label,
                    new_session=True,
                )
                started_warm = True
            except (OSError, RuntimeError):
                started_warm = False
        if not started_warm:
            task_file = _write_temp_text(prompt_body)
            proc = _launch_worker(
                target_model,
                cwd,
                mode,
                new_run_id,
                label,
                task_file,
                effort=effort_val,
                role=role_val,
                parent_session_id=(parent_id or parent_session_id or ""),
            )
            seed_meta["pid"] = proc.pid
            (RUNS_DIR / ("%s.meta.json" % new_run_id)).write_text(json.dumps(seed_meta, indent=2) + "\n", encoding="utf-8", newline="\n")
        result = {"ok": True, "id": canonical_new, "run_id": new_run_id, "handoff_from": meta["id"], "warm": started_warm}

    src_id = meta["id"]
    moved_preview = None
    prefs_snapshot = None
    try:
        with _WOLFEDEN_CONFIG_LOCK:
            cur_cfg = _read_wolfeden_config()
            cfg_updates = {}
            custom_titles = _clean_custom_titles(cur_cfg.get("custom_titles"))
            src_title = custom_titles.get(src_id)
            if not src_title:
                for aid in (meta.get("alias_ids") or ()):
                    src_title = custom_titles.get(aid)
                    if src_title:
                        break
            if src_title:
                custom_titles[canonical_new] = src_title
                cfg_updates["custom_titles"] = custom_titles
            status_previews = _clean_status_previews(cur_cfg.get("status_previews"))
            src_preview = _resolve_preview_for_session(meta, status_previews)
            if src_preview:
                status_previews[canonical_new] = dict(src_preview)
                if len(status_previews) > 500:
                    oldest_key = min(
                        (k for k in status_previews if k != canonical_new),
                        key=lambda k: status_previews[k].get("updated_at") or "",
                    )
                    status_previews.pop(oldest_key, None)
                cfg_updates["status_previews"] = status_previews
                moved_preview = dict(src_preview)
            pinned_ids = _clean_id_list(cur_cfg.get("pinned_ids"))
            archived_ids = _clean_archived_ids(cur_cfg.get("archived_ids"))
            prefs_changed = False
            if src_id in pinned_ids and canonical_new not in pinned_ids:
                _append_id_capped(pinned_ids, canonical_new)
                cfg_updates["pinned_ids"] = pinned_ids
                prefs_changed = True
            if archive_old:
                if src_id not in archived_ids:
                    _append_id_capped(archived_ids, src_id, limit=ARCHIVED_IDS_LIMIT)
                    if sessions:
                        # The source id was just archived; keep it plus anything the
                        # caller's snapshot still sees as live.
                        archived_ids = _gc_archived_ids(
                            archived_ids, sessions=sessions, preserve_ids={src_id})
                    cfg_updates["archived_ids"] = archived_ids
                    prefs_changed = True
                if src_id in pinned_ids:
                    pinned_ids = [x for x in pinned_ids if x != src_id]
                    cfg_updates["pinned_ids"] = pinned_ids
                    prefs_changed = True
            if prefs_changed:
                prefs_ver = _next_prefs_version(cur_cfg)
                cfg_updates["prefs_version"] = prefs_ver
            if cfg_updates:
                _write_wolfeden_config(cfg_updates)
                if prefs_changed:
                    prefs_snapshot = {
                        "archived_ids": archived_ids,
                        "pinned_ids": pinned_ids,
                        "prefs_version": prefs_ver,
                    }
    except OSError:
        pass
    if prefs_snapshot is not None:
        _SIDEBAR_SSE_HUB.publish("prefs", prefs_snapshot)
    if moved_preview is not None:
        _SIDEBAR_SSE_HUB.publish("preview", {
            "id": canonical_new,
            "status_preview": moved_preview["text"],
            "status_preview_kind": moved_preview["kind"],
            "status_preview_updated_at": moved_preview["updated_at"],
        })
    try:
        st_proj = _projects.load_projects_state()
        src_proj_id = (st_proj.get("thread_projects") or {}).get(src_id)
        if src_proj_id:
            _projects.assign_thread_project(canonical_new, src_proj_id)
    except (OSError, ValueError, LookupError):
        pass
    return result


# --- Heavy boot endpoint caches ---------------------------------------------------------

_PROVIDERS_CACHE_LOCK = threading.Lock()
_PROVIDERS_CACHE = {"ts": 0.0, "data": None}
_PROVIDERS_CACHE_TTL_S = 15.0

_SKILLS_AUDIT_CACHE_LOCK = threading.Lock()
_SKILLS_AUDIT_CACHE = {"ts": 0.0, "data": None}
_SKILLS_AUDIT_CACHE_TTL_S = 30.0


def _invalidate_providers_cache():
    """Drop the /api/providers TTL cache."""
    with _PROVIDERS_CACHE_LOCK:
        _PROVIDERS_CACHE["ts"] = 0.0
        _PROVIDERS_CACHE["data"] = None


def _get_providers_cached(refresh=False):
    """/api/providers payload behind a short TTL cache: provider detection
    probes local CLIs and is far too heavy to rerun on every page load."""
    if not refresh:
        with _PROVIDERS_CACHE_LOCK:
            cached = _PROVIDERS_CACHE["data"]
            if cached is not None and (time.monotonic() - _PROVIDERS_CACHE["ts"]) < _PROVIDERS_CACHE_TTL_S:
                return copy.deepcopy(cached)
    payload = {
        "providers": _providers.detect_providers(probe_local=True),
        "models": list(_providers.PROVIDER_MODELS.values()),
    }
    with _PROVIDERS_CACHE_LOCK:
        _PROVIDERS_CACHE["data"] = payload
        _PROVIDERS_CACHE["ts"] = time.monotonic()
    return copy.deepcopy(payload)


def _invalidate_skills_audit_cache():
    """Drop the /api/skills/audit TTL cache right after proposal mutations."""
    with _SKILLS_AUDIT_CACHE_LOCK:
        _SKILLS_AUDIT_CACHE["ts"] = 0.0
        _SKILLS_AUDIT_CACHE["data"] = None


def _get_skills_audit_cached(refresh=False):
    """/api/skills/audit payload behind a short TTL cache: the audit walks the
    skill tree and the recall index, which the sidebar boot fetch should not
    trigger more than once per TTL."""
    if not refresh:
        with _SKILLS_AUDIT_CACHE_LOCK:
            cached = _SKILLS_AUDIT_CACHE["data"]
            if cached is not None and (time.monotonic() - _SKILLS_AUDIT_CACHE["ts"]) < _SKILLS_AUDIT_CACHE_TTL_S:
                return copy.deepcopy(cached)
    payload = _curator.audit_skills(repo_dir=ROOT, recall_index=_get_recall_index())
    with _SKILLS_AUDIT_CACHE_LOCK:
        _SKILLS_AUDIT_CACHE["data"] = payload
        _SKILLS_AUDIT_CACHE["ts"] = time.monotonic()
    return copy.deepcopy(payload)


# --- HTTP handler ---------------------------------------------------------------------


def _json_bytes(payload):
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _parse_local_image_path(raw_path):
    """Validate a /api/local-image path parameter and return an absolute local path.

    Raises ValueError (HTTP 400) for malformed input and PermissionError
    (HTTP 403) for anything that must never be served (remote hosts, UNC
    shares, relative paths, NUL bytes).
    """
    if not isinstance(raw_path, str):
        raise ValueError("invalid image path")
    p = raw_path.strip()
    if not p or "\x00" in p or "%00" in p.lower():
        raise ValueError("invalid image path")
    if p.lower().startswith("file://"):
        parsed = urllib.parse.urlparse(p)
        netloc = parsed.netloc or ""
        is_drive = len(netloc) == 2 and netloc[0].isalpha() and netloc[1] == ":"
        if netloc and netloc.lower() != "localhost" and not is_drive:
            raise PermissionError("remote file URIs are not allowed")
        p = urllib.parse.unquote(parsed.path)
        if "\x00" in p:
            raise ValueError("invalid image path")
        if is_drive:
            p = netloc + p
    else:
        if p.startswith("\\\\") or p.startswith("//"):
            raise PermissionError("network paths are not allowed")
        if "%" in p and not os.path.exists(p):
            unquoted = urllib.parse.unquote(p)
            if "\x00" in unquoted:
                raise ValueError("invalid image path")
            p = unquoted
    # file:///C:/... and /C:/... both mean C:/...
    p = re.sub(r"^/+([A-Za-z]:[\\/])", r"\1", p)
    # Re-check for UNC/network paths after unquoting and drive-prefix stripping:
    # blocks double-encoded %2F%2F... and file://localhost//evil/share/... while
    # still letting file:///C:/... (parsed.path "/C:/...") become C:/...
    if p.startswith("\\\\") or p.startswith("//"):
        raise PermissionError("network paths are not allowed")
    if not (os.path.isabs(p) or re.match(r"^[A-Za-z]:[\\/]", p)):
        raise PermissionError("path must be absolute")
    return p


def _local_image_extra_dir_candidates(val):
    """Yield path strings from an extra_dirs entry ({"path": ...}/{"dir": ...} dict or str)."""
    if isinstance(val, str):
        yield val
    elif isinstance(val, dict):
        for key in ("path", "dir"):
            item = val.get(key)
            if isinstance(item, str):
                yield item


def _local_image_allowed_roots():
    """Resolve the directories /api/local-image may serve from, on every request.

    Roots are collected dynamically (no caching) so project registrations and
    the test sandbox are always honored. Filesystem roots and the bare home
    directory are excluded so a fallback default cwd can never expose $HOME.
    """
    candidates = []
    try:
        st = _projects.load_projects_state() or {}
        for proj in st.get("projects") or []:
            if not isinstance(proj, dict):
                continue
            for key in ("root_cwd", "cwd"):
                val = proj.get(key)
                if isinstance(val, str) and val.strip():
                    candidates.append(val)
            for item in proj.get("extra_dirs") or []:
                candidates.extend(_local_image_extra_dir_candidates(item))
    except Exception:
        pass
    candidates.append(str(ROOT))
    try:
        candidates.append(str(_get_default_cwd() or ""))
    except Exception:
        pass
    try:
        for root in _agy_store._brain_roots():
            candidates.append(str(root))
    except Exception:
        pass
    candidates.append(str(pathlib.Path(WOLFEDEN_CONFIG_PATH).parent))
    claude_home = os.environ.get("CLAUDE_HOME", "")
    if claude_home and claude_home.strip():
        candidates.append(claude_home.strip())
    home_real = os.path.realpath(str(pathlib.Path.home()))
    roots = []
    seen = set()
    for cand in candidates:
        if not cand or not str(cand).strip():
            continue
        try:
            real = os.path.realpath(os.path.expanduser(str(cand)))
        except OSError:
            continue
        if not real:
            continue
        # Skip filesystem roots (C:\, /) and the bare home directory.
        if pathlib.Path(real) == pathlib.Path(real).parent:
            continue
        if os.path.normcase(real) == os.path.normcase(home_real):
            continue
        key = os.path.normcase(real)
        if key in seen:
            continue
        seen.add(key)
        roots.append(real)
    return roots


def _is_path_within_roots(real_target, allowed_roots):
    """True when real_target is inside (or equal to) one of the allowed roots."""
    target_norm = os.path.normcase(real_target)
    for root in allowed_roots:
        root_norm = os.path.normcase(root)
        try:
            if os.path.commonpath([target_norm, root_norm]) == root_norm:
                return True
        except ValueError:
            # Different drives on Windows, or mixed absolute/relative: not within.
            continue
    return False


class WolfeDenHandler(BaseHTTPRequestHandler):
    server_version = "WolfeDen/1.0"

    def log_message(self, fmt, *args):
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
        sys.stderr.write("[%s] %s - %s\n" % (ts, self.address_string(), fmt % args))

    def _send(self, status, body, content_type="application/json; charset=utf-8", cache_control="no-store", extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        for hdr_key, hdr_val in (extra_headers or {}).items():
            self.send_header(str(hdr_key), str(hdr_val))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _json(self, status, payload, extra_headers=None):
        self._send(status, _json_bytes(payload), extra_headers=extra_headers)

    def _read_json_body(self, max_bytes=1_000_000):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > max_bytes:
            raise ValueError("missing or oversized body")
        raw = self.rfile.read(length)
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("body must be a JSON object")
        return payload

    def _route(self):
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        raw_parts = [p for p in parsed.path.split("/") if p]
        path = urllib.parse.unquote(parsed.path)
        return path, raw_parts, query

    def _resolve_caller(self):
        return _resolve_caller_from_headers(getattr(self, "headers", None))

    def _require_valid_caller(self):
        caller = self._resolve_caller()
        if caller.get("kind") == "invalid_token":
            self._json(401, {"error": "invalid_thread_token", "code": "invalid_thread_token"})
            return None
        return caller

    def do_GET(self):
        try:
            self._handle_get()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            self.log_message("GET %s failed: %r", self.path, exc)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def _handle_get(self):
        path, parts, query = self._route()
        if path == "/api/health" and len(parts) == 2:
            # Body stays {"ok": True} for existing probes; the pid/start headers
            # let the UI notice a fresh process after a self-restart.
            self._json(200, {"ok": True}, extra_headers={
                "X-WolfeDen-Pid": str(os.getpid()),
                "X-WolfeDen-Started-At": _SERVER_STARTED_AT,
            })
            return
        if path in ("/", "/index.html"):
            try:
                body = INDEX_HTML.read_bytes()
            except OSError:
                self._json(500, {"error": "WolfeDen UI not found"})
                return
            self._send(200, body, "text/html; charset=utf-8")
            return
        if path in ("/guide", "/guide.html"):
            try:
                body = GUIDE_HTML.read_bytes()
            except OSError:
                self._json(404, {"error": "WolfeDen guide not found"})
                return
            self._send(200, body, "text/html; charset=utf-8")
            return
        if len(parts) == 2 and parts[0] == "assets":
            self._serve_asset(parts[1])
            return
        if path == "/api/events" and len(parts) == 2:
            self._stream_events()
            return
        if path == "/api/local-image" and len(parts) == 2:
            self._serve_local_image(query)
            return
        if DEMO_MODE:
            if path == "/api/providers" and len(parts) == 2:
                self._json(200, {
                    "providers": {
                        "claude": {"label": "Claude Code", "available": True, "detail": "Claude Pro/Max CLI ready"},
                        "antigravity": {"label": "Antigravity (Gemini)", "available": True, "detail": "Neon Pack ready"},
                        "codex": {"label": "Codex (OpenAI)", "available": True, "detail": "GPT-5 via OpenRouter/CLI"},
                        "openrouter": {"label": "OpenRouter (CCR)", "available": True, "detail": "52+ curated / 400+ CCR frontier models"},
                        "local-vllm": {"label": "Local vLLM", "available": True, "detail": "Listening on :8100"},
                        "local-basalt": {"label": "Local Basalt", "available": True, "detail": "Listening on :8085"},
                    },
                    "models": list(_providers.PROVIDER_MODELS.values()),
                })
                return
            if path == "/api/profiles" and len(parts) == 2:
                self._json(200, _providers._default_state())
                return
            if path == "/api/alphas" and len(parts) == 2:
                self._json(200, {"alphas": _demo_data.DEMO_ALPHAS})
                return
            if path == "/api/councils" and len(parts) == 2:
                self._json(200, {"councils": _demo_data.DEMO_COUNCILS})
                return
            if len(parts) == 3 and parts[:2] == ["api", "councils"]:
                c_obj = next((c for c in _demo_data.DEMO_COUNCILS if c["id"] == parts[2]), None)
                self._json(200 if c_obj else 404, c_obj or {"error": "council not found"})
                return
            if path == "/api/config" and len(parts) == 2:
                ver = _read_app_version()
                self._json(200, {
                    "default_cwd": "~/projects/acme-api",
                    "recent_cwds": ["~/projects/acme-api", "~/projects/acme-web"],
                    "app_version": ver,
                    "update_channel": "stable",
                    "auto_update": True,
                    "update_status": {"state": "up_to_date", "current_version": ver, "channel": "stable", "detail": "Up to date on v" + ver},
                    "pinned_ids": ["claude:demo-wolfe-main"],
                    "archived_ids": [],
                    "prefs_version": 0,
                    "custom_titles": {},
                    "status_previews": {},
                    "auto_archive_pups": True,
                    "auto_archive_councils": False,
                    "warm_sessions_enabled": True,
                    "warm_session_ttl_minutes": 20,
                    "warm_pool_count": 1,
                    "auto_compact_enabled": DEFAULT_AUTO_COMPACT_ENABLED,
                    "auto_compact_threshold_pct": DEFAULT_AUTO_COMPACT_THRESHOLD_PCT,
                    "low_spend_mode": False,
                    "low_spend_auto_switch": True,
                    "claude_daily_limit_usd": 40.0,
                    "claude_weekly_limit_usd": 200.0,
                    "antigravity_weekly_limit_usd": DEFAULT_ANTIGRAVITY_WEEKLY_LIMIT_USD,
                    "codex_weekly_limit_usd": DEFAULT_CODEX_WEEKLY_LIMIT_USD,
                    "maintenance_mode": False,
                    "spend_guard": {
                        **_demo_data.build_demo_spend_guard(),
                        "antigravity_weekly_limit_usd": DEFAULT_ANTIGRAVITY_WEEKLY_LIMIT_USD,
                        "codex_weekly_limit_usd": DEFAULT_CODEX_WEEKLY_LIMIT_USD,
                    },
                    "overload_guard_enabled": True,
                    "overload_max_running": DEFAULT_OVERLOAD_MAX_RUNNING,
                    "overload_max_wip_tasks": DEFAULT_OVERLOAD_MAX_WIP_TASKS,
                    "overload_max_queued_tasks": DEFAULT_OVERLOAD_MAX_QUEUED_TASKS,
                    "overload_burst_10m": DEFAULT_OVERLOAD_BURST_10M,
                    "overload_burn_rate_usd_hr": DEFAULT_OVERLOAD_BURN_RATE_USD_HR,
                    "routing_policy": dict(_providers.DEFAULT_ROUTING_POLICY),
                    "visible_thread_tags": dict(DEFAULT_VISIBLE_THREAD_TAGS),
                    "workload_guard": {
                        "enabled": True,
                        "overloaded": False,
                        "level": "ok",
                        "summary": "",
                        "recommendation": "",
                        "counts": {
                            "running_agents": 1,
                            "running_claude": 1,
                            "running_alphas": 1,
                            "running_betas": 0,
                            "running_pups": 0,
                            "in_progress_tasks": 1,
                            "unattended_wip_tasks": 0,
                            "queued_tasks": 1,
                            "blocked_tasks": 0,
                            "recent_launches_10m": 0,
                            "burn_rate_usd_hr": 0.4,
                            "peak_quota_pct": 24.0,
                        },
                        "limits": {
                            "max_running": DEFAULT_OVERLOAD_MAX_RUNNING,
                            "configured_max_running": DEFAULT_OVERLOAD_MAX_RUNNING,
                            "max_wip_tasks": DEFAULT_OVERLOAD_MAX_WIP_TASKS,
                            "configured_max_wip_tasks": DEFAULT_OVERLOAD_MAX_WIP_TASKS,
                            "max_queued_tasks": DEFAULT_OVERLOAD_MAX_QUEUED_TASKS,
                            "burst_10m": DEFAULT_OVERLOAD_BURST_10M,
                            "burn_rate_usd_hr": DEFAULT_OVERLOAD_BURN_RATE_USD_HR,
                        },
                        "reasons": [],
                    },
                    "model_display_mode": "claude",
                    "model_aliases": dict(DEFAULT_MODEL_ALIASES),
                    "pack_profiles": _providers._default_state(),
                    "alphas": _demo_data.DEMO_ALPHAS,
                    "projects": [],
                    "thread_projects": {},
                    "den_lead": {**_projects.default_den_lead(), "alpha": None, "seat_status": "offline", "unread_inbox_count": 0},
                    "ngrok_enabled": False,
                    "ngrok_domain": "",
                    "ngrok_oauth_provider": "google",
                    "ngrok_oauth_email": "",
                    "ngrok_allow_unauthenticated": False,
                    "ngrok_status": {"state": "off", "detail": "Off"},
                })
                return
            if path == "/api/sessions" and len(parts) == 2:
                self._json(200, {"sessions": _demo_data.DEMO_SESSIONS})
                return
            if path == "/api/usage" and len(parts) == 2:
                self._json(200, _demo_data.build_demo_usage(query.get("window", ["7d"])[0]))
                return
            if path == "/api/spend-guard" and len(parts) == 2:
                self._json(200, {
                    **_demo_data.build_demo_spend_guard(),
                    "antigravity_weekly_limit_usd": DEFAULT_ANTIGRAVITY_WEEKLY_LIMIT_USD,
                    "codex_weekly_limit_usd": DEFAULT_CODEX_WEEKLY_LIMIT_USD,
                })
                return
            if path == "/api/tasks" and len(parts) == 2:
                q_type = str(query.get("type", [""])[0] or "").strip().lower()
                if q_type == "bg":
                    self._json(200, {"ok": True, "tasks": [], "bg_tasks": []})
                else:
                    self._json(200, {"tasks": _demo_data.DEMO_TASKS, "archived": [], "bg_tasks": []})
                return
            if path == "/api/projects" and len(parts) == 2:
                self._json(200, {"projects": [], "thread_projects": {}})
                return
            if path == "/api/projects/directory" and len(parts) == 3:
                self._json(200, {"projects": []})
                return
            if path == "/api/den-lead" and len(parts) == 2:
                self._json(200, {
                    "ok": True,
                    "den_lead": {**_projects.default_den_lead(), "alpha": None, "seat_status": "offline", "unread_inbox_count": 0},
                })
                return
            if path == "/api/approvals" and len(parts) == 2:
                self._json(200, {"ok": True, "approvals": [], "count": 0})
                return
            if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] in (
                "memory", "fence-events", "permissions", "approvals"
            ):
                self._json(404, {"error": "project not found"})
                return
            if len(parts) == 5 and parts[:2] == ["api", "projects"] and parts[3:] == ["bridge", "inbox"]:
                self._json(404, {"error": "project not found"})
                return
            if path == "/api/bridge/log" and len(parts) == 3:
                self._json(200, {"ok": True, "entries": [], "count": 0})
                return
            if path == "/api/permissions" and len(parts) == 2:
                scope_d = str(query.get("scope", ["user"])[0] or "user").strip().lower()
                if scope_d not in _permissions.VALID_SCOPES:
                    self._json(400, {"error": "invalid scope"})
                    return
                self._json(200, {
                    "ok": True,
                    "scope": scope_d,
                    "cwd": "~/projects/acme-api" if scope_d == "project" else "",
                    "settings_path": "~/projects/acme-api/.claude/settings.local.json" if scope_d == "project" else "~/.claude/settings.json",
                    "exists": True,
                    "allow": ["Bash(git status:*)", "Bash(python -m unittest:*)"],
                    "deny": list(_permissions.PROTECTED_DENY_PATTERNS),
                    "additional_directories": [],
                    "protected_deny": list(_permissions.PROTECTED_DENY_PATTERNS),
                    "agy": {
                        "settings_path": "~/.gemini/antigravity-cli/settings.json",
                        "exists": True,
                        "allow": [],
                        "deny": [],
                    },
                })
                return
            if path == "/api/setup/hardware" and len(parts) == 3:
                cat = _recommender.load_model_catalog(refresh_remote=False, ccr_paths=[])
                self._json(200, {"hardware": _demo_data.DEMO_HARDWARE, "catalog_stats": cat.get("stats", {})})
                return
            if path == "/api/ccr/status" and len(parts) == 3:
                self._json(200, {
                    "installed": True,
                    "db_path": "~/ccr/config.sqlite",
                    "gateway": {"enabled": True, "host": "127.0.0.1", "port": 3456, "running": True},
                    "providers": [
                        {"name": "OpenRouter", "api_base_url": "https://openrouter.ai/api/v1", "models": list(_ccr_mgr.FRONTIER_GEMINI_PACK), "has_key": True, "has_transformer": False},
                        {"name": "Basalt", "api_base_url": "http://127.0.0.1:8085/v1", "models": ["qwen4-35b-a3b", "Qwen4-35B-A3B-NVFP4"], "has_key": False, "has_transformer": False},
                        {"name": "vLLM", "api_base_url": "http://127.0.0.1:8100/v1", "models": ["qwen4-35b-a3b"], "has_key": False, "has_transformer": False},
                    ],
                    "profiles": [{"id": "open-router", "name": "Open Router", "agent": "claude-code", "scope": "ccr", "enabled": True, "opusModel": "OpenRouter,google/gemini-3.1-pro-preview", "sonnetModel": "OpenRouter,deepseek/deepseek-v4.1-flash", "haikuModel": "Basalt,qwen4-35b-a3b"}],
                    "presets": _ccr_mgr.PROVIDER_PRESETS,
                    "frontier_pack": list(_ccr_mgr.FRONTIER_GEMINI_PACK),
                })
                return
            if path == "/api/sessions/search" and len(parts) == 3:
                caller = self._require_valid_caller()
                if caller is None:
                    return
                st_s, body_s = _session_ops.search_sessions(query, caller=caller, srv=sys.modules[__name__])
                self._json(st_s, body_s)
                return
            if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "status":
                caller = self._require_valid_caller()
                if caller is None:
                    return
                st_s, body_s = _session_ops.get_session_status(parts[2], caller=caller, srv=sys.modules[__name__])
                self._json(st_s, body_s)
                return
            if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
                sid = urllib.parse.unquote(parts[2])
                meta = next((s for s in _demo_data.DEMO_SESSIONS if s["id"] == sid), _demo_data.DEMO_SESSIONS[0])
                after = int(query.get("after", ["0"])[0] or 0)
                items = _demo_data.DEMO_THREAD_ITEMS[after:] if meta["id"] == "claude:demo-wolfe-main" else [
                    {"kind": "assistant", "timestamp": meta["updated_at"], "text": f"**{meta['display_title']}** active on `{meta['resolved_model']}`."}
                ][after:]
                total = len(_demo_data.DEMO_THREAD_ITEMS) if meta["id"] == "claude:demo-wolfe-main" else 1
                self._json(200, {"meta": meta, "items": items, "total": total})
                return
        if path == "/api/providers" and len(parts) == 2:
            refresh = query.get("refresh", [""])[0].strip().lower() in ("1", "true", "yes")
            self._json(200, _get_providers_cached(refresh=refresh))
            return
        if path == "/api/profiles" and len(parts) == 2:
            self._json(200, _providers.load_profiles_state())
            return
        if path == "/api/alphas" and len(parts) == 2:
            self._json(200, {"alphas": _council.list_alphas()})
            return
        if path == "/api/councils" and len(parts) == 2:
            self._json(200, {"councils": _council.list_councils()})
            return
        if path == "/api/den-lead" and len(parts) == 2:
            caller = self._require_valid_caller()
            if caller is None:
                return
            self._json(200, {"ok": True, "den_lead": _enrich_den_lead()})
            return
        if path == "/api/approvals" and len(parts) == 2:
            caller = self._require_valid_caller()
            if caller is None:
                return
            st_proj = _projects.load_projects_state() or {}
            tp = st_proj.get("thread_projects") or {}
            p_map = {str(p.get("id") or ""): p for p in (st_proj.get("projects") or []) if isinstance(p, dict)}
            sessions_list = _list_sessions()
            s_map = {str(s.get("id") or ""): s for s in sessions_list if isinstance(s, dict)}
            if caller["tier"] in ("human", "den_lead"):
                q_pid = str(query.get("project_id", [""])[0] or "").strip()
                filter_pid = q_pid if q_pid else None
            else:
                c_pid = str(caller.get("project_id") or "").strip()
                if c_pid:
                    filter_pid = c_pid
                else:
                    c_tid = str(caller.get("thread_id") or "").strip()
                    items = [
                        it for it in _APPROVALS.list_all(thread_projects=tp, projects_by_id=p_map, sessions_by_id=s_map)
                        if c_tid and it.get("session_key") == c_tid
                    ]
                    self._json(200, {"ok": True, "approvals": items, "count": len(items)})
                    return
            items = _APPROVALS.list_all(
                thread_projects=tp,
                projects_by_id=p_map,
                sessions_by_id=s_map,
                project_id=filter_pid,
            )
            self._json(200, {"ok": True, "approvals": items, "count": len(items)})
            return
        if path == "/api/projects" and len(parts) == 2:
            st_proj = _projects.load_projects_state()
            self._json(200, {
                "projects": _projects.enrich_projects(st_proj, _list_sessions()),
                "thread_projects": st_proj["thread_projects"],
            })
            return
        if path == "/api/projects/directory" and len(parts) == 3:
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["tier"] in ("beta", "pup"):
                self._json(403, {
                    "error": "Project directory is restricted to Alphas and Human callers",
                    "code": "alpha_only",
                })
                return
            self._json(200, {"projects": _projects.list_projects_directory()})
            return
        if len(parts) == 3 and parts[:2] == ["api", "projects"]:
            caller = self._require_valid_caller()
            if caller is None:
                return
            pid_raw = urllib.parse.unquote(parts[2])
            st_proj = _projects.load_projects_state()
            enriched_all = _projects.enrich_projects(st_proj, _list_sessions())
            proj_obj = next(
                (
                    p for p in enriched_all
                    if str(p.get("id") or "") == pid_raw
                    or str(p.get("slug") or "").lower() == pid_raw.lower()
                    or pid_raw.lower() in [str(a or "").lower() for a in (p.get("legacy_slug_aliases") or [])]
                ),
                None,
            )
            if proj_obj is None:
                self._json(404, {"error": "project not found"})
                return
            if caller["tier"] in ("alpha", "beta", "pup"):
                if not caller.get("project_id") or caller["project_id"] != proj_obj["id"]:
                    self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                    return
            self._json(200, {"ok": True, "project": proj_obj})
            return
        if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "packs":
            caller = self._require_valid_caller()
            if caller is None:
                return
            pid_raw = urllib.parse.unquote(parts[2])
            st_proj = _projects.load_projects_state()
            enriched_all = _projects.enrich_projects(st_proj, _list_sessions())
            proj_obj = next(
                (
                    p for p in enriched_all
                    if str(p.get("id") or "") == pid_raw
                    or str(p.get("slug") or "").lower() == pid_raw.lower()
                    or pid_raw.lower() in [str(a or "").lower() for a in (p.get("legacy_slug_aliases") or [])]
                ),
                None,
            )
            if proj_obj is None:
                self._json(404, {"error": "project not found"})
                return
            if caller["tier"] in ("alpha", "beta", "pup"):
                if not caller.get("project_id") or caller["project_id"] != proj_obj["id"]:
                    self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                    return
            self._json(200, {
                "ok": True,
                "project_id": proj_obj["id"],
                "packs": proj_obj.get("packs") or [],
                "primary_pack_id": proj_obj.get("primary_pack_id"),
                "pack_policy": proj_obj.get("pack_policy"),
            })
            return
        if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "memory":
            caller = self._require_valid_caller()
            if caller is None:
                return
            pid = urllib.parse.unquote(parts[2])
            if caller["tier"] in ("alpha", "beta", "pup") and caller.get("project_id") != pid:
                self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                return
            proj = _projects.get_project(pid)
            if proj is None:
                self._json(404, {"error": "project not found"})
                return
            mem = _memory.load_project_memory(
                proj["id"],
                root_cwd=proj.get("root_cwd") or proj.get("cwd"),
                projects_dir=_projects._resolve_projects_dir(),
            )
            self._json(200, {"ok": True, **mem})
            return
        if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "fence-events":
            caller = self._require_valid_caller()
            if caller is None:
                return
            pid = urllib.parse.unquote(parts[2])
            if caller["tier"] in ("alpha", "beta", "pup") and caller.get("project_id") != pid:
                self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                return
            limit_raw = query.get("limit", ["50"])[0]
            unacked_only = str(query.get("unacked_only", ["0"])[0]).strip().lower() in ("1", "true", "yes")
            try:
                res = _projects.list_fence_events(pid, limit=limit_raw, unacked_only=unacked_only)
            except LookupError:
                self._json(404, {"error": "project not found"})
                return
            self._json(200, {"ok": True, **res})
            return
        if (
            (len(parts) == 5 and parts[:2] == ["api", "projects"] and parts[3:] == ["bridge", "inbox"])
            or (len(parts) == 6 and parts[:2] == ["api", "projects"] and parts[4:] == ["bridge", "inbox"])
        ):
            caller = self._bridge_caller_or_denied(
                alpha_only_message="Project bridge inbox is restricted to Project Alphas and Human callers"
            )
            if caller is None:
                return
            if len(parts) == 6:
                target_raw = "%s/%s" % (urllib.parse.unquote(parts[2]), urllib.parse.unquote(parts[3]))
            else:
                target_raw = urllib.parse.unquote(parts[2])
            pack_q = query.get("pack_id", [None])[0] or None
            try:
                proj = _bridge.resolve_project_target(target_raw, pack_ref=pack_q)
            except _bridge.BridgeError as exc:
                self._json(exc.status_code, {"error": str(exc), "code": exc.code, **exc.extra})
                return
            if proj is None:
                self._json(404, {"error": "project not found"})
                return
            if caller["tier"] == "alpha" and caller.get("project_id") != proj["id"]:
                self._json(403, {
                    "error": "cross_project_denied: Alpha cannot read another project's bridge inbox",
                    "code": "cross_project_denied",
                })
                return
            status_f = query.get("status", ["unread"])[0]
            limit_raw = query.get("limit", ["100"])[0]
            explicit_pack = len(parts) == 6 or "/" in target_raw or bool(pack_q)
            try:
                msgs = _bridge.list_inbox(
                    proj["id"],
                    status=status_f,
                    limit=limit_raw,
                    pack_id=proj.get("resolved_pack_id") if explicit_pack else None,
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            inbox_resp = {
                "ok": True,
                "project_id": proj["id"],
                "status": status_f,
                "messages": msgs,
                "unread_count": _bridge.unread_inbox_count(proj["id"]),
            }
            if explicit_pack:
                inbox_resp["pack_id"] = proj.get("resolved_pack_id")
            self._json(200, inbox_resp)
            return
        if path == "/api/bridge/log" and len(parts) == 3:
            caller = self._bridge_caller_or_denied(
                alpha_only_message="Bridge audit log is restricted to Alphas and Human callers"
            )
            if caller is None:
                return
            limit_raw = query.get("limit", ["100"])[0]
            if caller["tier"] == "alpha":
                caller_pid = str(caller.get("project_id") or "").strip()
                entries = _bridge.list_bridge_log(limit=limit_raw, project_id=caller_pid) if caller_pid else []
            else:
                filter_pid = str(query.get("project_id", [""])[0] or "").strip()
                if filter_pid:
                    filter_proj = _bridge.resolve_project_target(filter_pid)
                    filter_pid = filter_proj["id"] if filter_proj else filter_pid
                entries = _bridge.list_bridge_log(limit=limit_raw, project_id=filter_pid or None)
            self._json(200, {"ok": True, "entries": entries, "count": len(entries)})
            return
        if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "permissions":
            caller = self._require_valid_caller()
            if caller is None:
                return
            pid = urllib.parse.unquote(parts[2])
            if caller["tier"] in ("alpha", "beta", "pup") and caller.get("project_id") != pid:
                self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                return
            proj = _projects.get_project(pid)
            if proj is None:
                self._json(404, {"error": "project not found"})
                return
            perms = _permissions.load_project_permissions(pid, projects_dir=_projects._resolve_projects_dir())
            self._json(200, {
                "ok": True,
                "project_id": pid,
                "permission_delegation": proj.get("permission_delegation"),
                "rules": perms["rules"],
                "audit": perms["audit"],
                "presets_catalog": _permissions.PROJECT_PERMISSION_PRESETS,
            })
            return
        if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "approvals":
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["tier"] == "pup":
                self._json(403, {
                    "error": "Pups cannot view or manage project approval queues",
                    "code": "pup_approval_denied",
                })
                return
            pid = urllib.parse.unquote(parts[2])
            if caller["tier"] in ("beta", "alpha") and caller["project_id"] and caller["project_id"] != pid:
                self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                return
            proj = _projects.get_project(pid)
            if proj is None:
                self._json(404, {"error": "project not found"})
                return
            tp = (_projects.load_projects_state() or {}).get("thread_projects") or {}
            items = _APPROVALS.list_for_project(pid, thread_projects=tp)
            self._json(200, {"ok": True, "project_id": pid, "approvals": items, "count": len(items)})
            return
        if len(parts) == 3 and parts[:2] == ["api", "councils"]:
            c_obj = _council.get_council(parts[2])
            if c_obj is None:
                self._json(404, {"error": "council not found"})
                return
            self._json(200, c_obj)
            return
        if path == "/api/config" and len(parts) == 2:
            self._json(200, _get_ui_config())
            return
        if path == "/api/permissions" and len(parts) == 2:
            self._get_permissions(query)
            return
        if path == "/api/routing/status" and len(parts) == 3:
            refresh = str(query.get("refresh", ["0"])[0]).lower() in ("1", "true", "yes")
            cfg = _read_wolfeden_config()
            self._json(200, {
                "native_cli": _providers.probe_native_cli_status(force=refresh),
                "routing_policy": _providers.sanitize_routing_policy(cfg.get("routing_policy")),
            })
            return
        if path == "/api/setup/hardware" and len(parts) == 3:
            hw = _recommender.detect_hardware()
            cat = _recommender.load_model_catalog(refresh_remote=False)
            self._json(200, {"hardware": hw, "catalog_stats": cat.get("stats", {})})
            return
        if path == "/api/ccr/status" and len(parts) == 3:
            try:
                self._json(200, _ccr_mgr.get_ccr_status(probe_gateway=True))
            except (ValueError, RuntimeError, OSError) as exc:
                self._json(500, {"error": str(exc)})
            return
        if path == "/api/catalog/models" and len(parts) == 3:
            refresh = str(query.get("refresh", ["0"])[0]).lower() in ("1", "true", "yes")
            cat = _recommender.load_model_catalog(refresh_remote=refresh)
            models = list(cat.get("models") or [])
            q_str = str(query.get("q", [""])[0]).strip().lower()
            fam_str = str(query.get("family", [""])[0]).strip().lower()
            if fam_str:
                models = [m for m in models if str(m.get("provider_family") or "").lower() == fam_str]
            if q_str:
                models = [
                    m for m in models
                    if q_str in str(m.get("id") or "").lower()
                    or q_str in str(m.get("display_name") or "").lower()
                    or q_str in str(m.get("route_key") or "").lower()
                ]
            self._json(200, {"models": models, "stats": cat.get("stats", {})})
            return
        if path == "/api/update/status":
            q_ch = query.get("channel", [None])[0]
            st = _run_repo_update(apply=False, channel=q_ch)
            self._json(200, {
                "current_version": st.get("current_version") or _read_app_version(),
                "channel": st.get("channel") or _get_ui_config().get("update_channel", DEFAULT_UPDATE_CHANNEL),
                "update_status": st,
                **st,
            })
            return
        if path == "/api/sessions" and len(parts) == 2:
            caller = self._require_valid_caller()
            if caller is None:
                return
            sessions = _list_sessions()
            tp = (_projects.load_projects_state() or {}).get("thread_projects") or {}
            if caller["tier"] in ("beta", "pup"):
                c_pid = caller.get("project_id") or ""
                if c_pid:
                    sessions = [s for s in sessions if _resolve_session_project_id(s, tp) == c_pid]
                else:
                    c_tid = caller.get("thread_id") or ""
                    sessions = [s for s in sessions if c_tid and s.get("id") == c_tid]
            elif caller["tier"] == "alpha" and caller.get("project_id"):
                c_pid = caller["project_id"]
                sessions = [s for s in sessions if _resolve_session_project_id(s, tp) == c_pid]
            else:
                q_pid = str(query.get("project_id", [""])[0] or "").strip()
                if q_pid:
                    sessions = [s for s in sessions if _resolve_session_project_id(s, tp) == q_pid]
            self._json(200, {"sessions": sessions, "workload_guard": _compute_workload_guard(sessions=sessions)})
            return
        if path == "/api/usage" and len(parts) == 2:
            window = query.get("window", ["7d"])[0]
            report = _compute_usage_report(window)
            # Attach a concise spend-guard summary. Never call _compute_spend_guard
            # inside _compute_usage_report itself: the guard computes usage reports,
            # so nesting them would recurse.
            try:
                if isinstance(report, dict):
                    report["spend_guard"] = _summarize_spend_guard_for_usage(_compute_spend_guard())
            except Exception:
                pass
            self._json(200, report)
            return
        if path == "/api/spend-guard" and len(parts) == 2:
            wants_force = str(query.get("force", ["0"])[0] or "").strip().lower() in ("1", "true", "yes", "on")
            if wants_force:
                _invalidate_spend_guard_cache()
            self._json(200, _compute_spend_guard(force=wants_force))
            return
        if path == "/api/tasks" and len(parts) == 2:
            caller = self._require_valid_caller()
            if caller is None:
                return
            # Agents always get the background-task list; anyone else gets it too
            # when a bg filter key is present, unless they explicitly ask for the
            # kanban board with type=kanban.
            q_type = str(query.get("type", [""])[0] or "").strip().lower()
            bg_filter_keys = ("owner_thread_id", "project_id", "status", "kind", "bg", "type")
            wants_bg = q_type != "kanban" and (
                caller.get("kind") == "agent"
                or any(k in query for k in bg_filter_keys)
            )
            if wants_bg:
                try:
                    bg_list = _get_bg_tasks().list_tasks(
                        caller=caller,
                        srv=sys.modules[__name__],
                        owner_thread_id=str(query.get("owner_thread_id", [""])[0] or "").strip() or None,
                        project_id=str(query.get("project_id", [""])[0] or "").strip() or None,
                        status=str(query.get("status", [""])[0] or "").strip() or None,
                        kind=str(query.get("kind", [""])[0] or "").strip() or None,
                    )
                except _bg_tasks.TaskError as exc:
                    self._json(exc.status, exc.to_body())
                    return
                self._json(200, {"ok": True, "tasks": bg_list, "bg_tasks": bg_list})
                return
            tasks_resp = _list_tasks()
            # Kanban board response keeps its exact existing keys; bg tasks ride
            # along as a supplementary list and a bg failure never breaks it.
            try:
                bg_list = _get_bg_tasks().list_tasks(caller=caller, srv=sys.modules[__name__])
            except _bg_tasks.TaskError:
                bg_list = []
            self._json(200, {
                **tasks_resp,
                "bg_tasks": bg_list,
                "workload_guard": _compute_workload_guard(tasks_payload=tasks_resp),
            })
            return
        if len(parts) == 3 and parts[:2] == ["api", "tasks"]:
            caller = self._require_valid_caller()
            if caller is None:
                return
            tid = urllib.parse.unquote(parts[2])
            try:
                tail = int(query.get("tail", ["200"])[0])
            except ValueError:
                self._json(400, {"error": "invalid tail or offset"})
                return
            try:
                off_raw = query.get("offset", [None])[0]
                offset = int(off_raw) if off_raw is not None and str(off_raw).strip() != "" else None
            except ValueError:
                self._json(400, {"error": "invalid tail or offset"})
                return
            try:
                res = _get_bg_tasks().get_task(
                    tid, caller=caller, srv=sys.modules[__name__], tail=tail, offset=offset
                )
            except _bg_tasks.TaskError as exc:
                self._json(exc.status, exc.to_body())
                return
            self._json(200, {"ok": True, **res})
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "stream":
            caller = self._require_valid_caller()
            if caller is None:
                return
            tid = urllib.parse.unquote(parts[2])
            try:
                off_raw = query.get("offset", [None])[0]
                offset = int(off_raw) if off_raw is not None and str(off_raw).strip() != "" else None
            except ValueError:
                self._json(400, {"error": "invalid tail or offset"})
                return
            try:
                snapshot, initial_out, next_off, truncated, q, unsub = _get_bg_tasks().subscribe(
                    tid, caller=caller, srv=sys.modules[__name__], offset=offset
                )
            except _bg_tasks.TaskError as exc:
                self._json(exc.status, exc.to_body())
                return
            self._stream_task_sse(snapshot, initial_out, next_off, truncated, q, unsub)
            return
        if path == "/api/recall/status" and len(parts) == 3:
            self._json(200, _get_recall_index().status())
            return
        if path == "/api/recall/search" and len(parts) == 3:
            q_str = query.get("q", [""])[0]
            prov = query.get("provider", [""])[0]
            proj = query.get("project", [""])[0]
            role_f = query.get("role", [""])[0]
            try:
                lim = int(query.get("limit", ["25"])[0])
            except ValueError:
                lim = 25
            idx = _get_recall_index()
            if idx.status().get("total_sessions", 0) == 0 and not DEMO_MODE:
                try:
                    _run_recall_reindex(force=False, max_sessions=200)
                except Exception:
                    pass
            res = idx.search(q_str, provider=prov, project=proj, role=role_f, limit=lim)
            res["status"] = idx.status()
            self._json(200, res)
            return
        if path == "/api/memory" and len(parts) == 2:
            self._json(200, _memory.get_memory_state())
            return
        if path == "/api/skills/audit" and len(parts) == 3:
            refresh = query.get("refresh", [""])[0].strip().lower() in ("1", "true", "yes")
            self._json(200, _get_skills_audit_cached(refresh=refresh))
            return
        if path == "/api/skills/proposals" and len(parts) == 3:
            st_f = query.get("status", ["pending"])[0]
            self._json(200, {"proposals": _curator.list_proposals(status=st_f)})
            return
        if path == "/api/schedules" and len(parts) == 2:
            sched = _get_cron_scheduler()
            self._json(200, {
                "schedules": sched.list_schedules(),
                "presets": _scheduler.SCHEDULE_PRESETS,
            })
            return
        if path == "/api/janitor/status" and len(parts) == 3:
            try:
                audit_limit = max(1, min(int(query.get("limit", ["20"])[0] or 20), 100))
            except (TypeError, ValueError):
                audit_limit = 20
            if not DEMO_MODE:
                _get_cron_scheduler()  # ensures the built-in schedule exists
            self._json(200, _get_janitor_service().get_status(audit_limit=audit_limit))
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "checkpoints":
            try:
                source, key = _decode_session_id(parts[2])
            except ValueError:
                self._json(400, {"error": "invalid session id"})
                return
            sid = "%s:%s" % (source, key)
            self._json(200, {"session_id": sid, "checkpoints": _checkpoints.list_checkpoints(sid)})
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "pr":
            tid = _validate_thread_id(urllib.parse.unquote(parts[2]))
            if not tid:
                self._json(400, {"error": "invalid session id"})
                return
            if not self._authorize_pr_route(tid, mutate=False):
                return
            binding = _get_pr_monitor().get_binding(tid)
            if not binding:
                self._json(200, {"ok": True, "bound": False, "thread_id": tid, "binding": None})
                return
            self._json(200, {
                "ok": True,
                "bound": True,
                "thread_id": tid,
                "binding": binding,
                "repo": binding.get("repo"),
                "pr_number": binding.get("pr_number"),
                "auto_fix": bool(binding.get("auto_fix")),
                "ci_state": binding.get("ci_state"),
                "failing_checks": list(binding.get("failing_checks") or []),
                "head_sha": binding.get("head_sha") or "",
                "url": binding.get("url") or "",
            })
            return
        if len(parts) == 6 and parts[:2] == ["api", "sessions"] and parts[3] == "checkpoints" and parts[5] == "diff":
            try:
                source, key = _decode_session_id(parts[2])
            except ValueError:
                self._json(400, {"error": "invalid session id"})
                return
            sid = "%s:%s" % (source, key)
            try:
                diff = _checkpoints.diff_checkpoint(sid, parts[4])
            except LookupError as exc:
                self._json(404, {"error": str(exc)})
                return
            except Exception as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, diff)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "diff":
            self._get_session_diff(parts[2])
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "stream":
            self._stream_session(parts[2], query.get("after", ["0"])[0])
            return
        if path == "/api/sessions/search" and len(parts) == 3:
            caller = self._require_valid_caller()
            if caller is None:
                return
            st_s, body_s = _session_ops.search_sessions(query, caller=caller, srv=sys.modules[__name__])
            self._json(st_s, body_s)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "status":
            caller = self._require_valid_caller()
            if caller is None:
                return
            st_s, body_s = _session_ops.get_session_status(parts[2], caller=caller, srv=sys.modules[__name__])
            self._json(st_s, body_s)
            return
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "sessions":
            self._get_session(parts[2], query.get("after", ["0"])[0])
            return
        # -- Track 2: Beads routes + Health Cockpit (thin HTTP layer over beads_store) --
        if path == "/api/beads/status" and len(parts) == 3:
            caller = self._require_valid_caller()
            if caller is None:
                return
            self._json(200, {"ok": True, **_beads_store.detect_beads_cli()})
            return
        if path == "/api/beads" and len(parts) == 2:
            ctx = self._resolve_beads_context(
                query.get("project_id", [""])[0],
                untrusted_cwd=query.get("project_cwd", [""])[0] or query.get("cwd", [""])[0],
            )
            if ctx is None:
                return
            ready_only = str(query.get("ready", [""])[0]).strip().lower() in ("1", "true", "yes")
            status = query.get("status", [None])[0] or None
            assignee = query.get("assignee", [None])[0] or None
            label = query.get("label", [None])[0] or None
            epic_id = query.get("epic_id", [None])[0] or None
            initiative = query.get("initiative", [None])[0] or None
            pack_id = query.get("pack_id", [None])[0] or None
            limit_raw = query.get("limit", [None])[0]
            limit = None
            if limit_raw is not None and str(limit_raw).strip() != "":
                try:
                    limit = int(str(limit_raw).strip())
                except ValueError:
                    self._json(400, {"error": "limit must be a positive integer"})
                    return
            enriched = str(query.get("enriched", [""])[0]).strip().lower() in ("1", "true", "yes")
            client = _beads_store.BeadsClient(allowed_roots=ctx["allowed_roots"])
            try:
                res = client.list_beads(
                    ctx["project_cwd"], status=status, ready_only=ready_only,
                    assignee=assignee, label=label, limit=limit,
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            if res.get("ok"):
                beads_list = res.get("beads") or []
                if enriched or pack_id:
                    beads_list = self._enrich_beads(beads_list, ctx["project_id"])
                elif epic_id or initiative:
                    # Resolve epic/parent chains and initiative labels so the
                    # filters below work without the full WolfeDen enrichment.
                    beads_list = _beads_store.enrich_epic_hierarchy(beads_list)
                if epic_id or initiative or pack_id:
                    beads_list = _beads_store.filter_beads(
                        beads_list, epic_id=epic_id, initiative=initiative, pack_id=pack_id
                    )
                res = dict(res, beads=beads_list, count=len(beads_list))
            self._send_beads_result(res, extra={"project_id": ctx["project_id"]})
            return
        if len(parts) == 3 and parts[:2] == ["api", "beads"]:
            ctx = self._resolve_beads_context(
                query.get("project_id", [""])[0],
                untrusted_cwd=query.get("project_cwd", [""])[0] or query.get("cwd", [""])[0],
            )
            if ctx is None:
                return
            bead_id = urllib.parse.unquote(parts[2])
            client = _beads_store.BeadsClient(allowed_roots=ctx["allowed_roots"])
            try:
                res = client.get_bead(ctx["project_cwd"], bead_id)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            if res.get("ok") and isinstance(res.get("bead"), dict):
                res = dict(res, bead=self._enrich_beads([res["bead"]], ctx["project_id"])[0])
            self._send_beads_result(res, extra={"project_id": ctx["project_id"]})
            return
        if path == "/api/cockpit/health" and len(parts) == 3:
            ctx = self._resolve_beads_context(
                query.get("project_id", [""])[0],
                allow_empty_project=True,
                untrusted_cwd=query.get("project_cwd", [""])[0] or query.get("cwd", [""])[0],
            )
            if ctx is None:
                return
            snap = _beads_store.build_cockpit_snapshot(
                ctx["project"], srv=sys.modules[__name__], state_dir=_projects._resolve_projects_dir()
            )
            self._json(200, snap)
            return
        if path == "/favicon.ico":
            self._serve_asset("wolf-favicon.svg")
            return
        if path == "/manifest.json":
            manifest = {
                "name": "WolfeDen",
                "short_name": "WolfeDen",
                "description": "Warm home base for packrun workers and Claude Code sessions",
                "start_url": "/",
                "scope": "/",
                "display": "standalone",
                "background_color": "#161311",
                "theme_color": "#161311",
                "icons": [
                    {"src": "/assets/wolf-icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                    {"src": "/assets/wolf-icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                    {"src": "/assets/wolf-favicon.svg", "sizes": "any", "type": "image/svg+xml"},
                ],
            }
            self._send(200, _json_bytes(manifest), "application/manifest+json; charset=utf-8")
            return
        if path == "/sw.js":
            sw_js = (
                'self.addEventListener("install", function () { self.skipWaiting(); });\n'
                'self.addEventListener("activate", function (ev) { ev.waitUntil(self.clients.claim()); });\n'
                'self.addEventListener("fetch", function () {});\n'
            ).encode("utf-8")
            self._send(200, sw_js, "application/javascript; charset=utf-8", cache_control="no-cache")
            return
        self._json(404, {"error": "not found"})

    def _serve_asset(self, raw_name):
        name = urllib.parse.unquote(raw_name)
        if not name or ".." in name or not re.match(r"^[A-Za-z0-9._-]+$", name):
            self._json(404, {"error": "not found"})
            return
        ext = pathlib.Path(name).suffix.lower()
        ctype = ASSET_CONTENT_TYPES.get(ext)
        if not ctype:
            self._json(404, {"error": "not found"})
            return
        body = None
        for root_dir in (ASSETS_DIR, DOCS_ASSETS_DIR):
            try:
                base = root_dir.resolve()
                target = (base / name).resolve()
            except OSError:
                continue
            if base in target.parents and target.is_file():
                try:
                    body = target.read_bytes()
                    break
                except OSError:
                    continue
        if body is None:
            self._json(404, {"error": "not found"})
            return
        self._send(200, body, ctype, cache_control="public, max-age=3600")

    def _serve_local_image(self, query):
        """Serve an allowlisted local image for inline chat rendering.

        Defense in depth, in order: demo-mode refusal, path parse (400/403),
        extension allowlist on the requested path, root allowlist on the
        resolved real path (before any existence check, so outside paths never
        become an existence oracle), extension allowlist again on the resolved
        path (blocks symlinks like ok.png -> secret.env), isfile, and the 25 MB
        cap. SVG responses carry a sandboxed CSP.
        """
        if DEMO_MODE:
            self._json(403, {"error": "local images are disabled in demo mode"})
            return
        raw_path = query.get("path", [""])[0]
        try:
            parsed_path = _parse_local_image_path(raw_path)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except PermissionError as exc:
            self._json(403, {"error": str(exc)})
            return
        req_ext = pathlib.Path(parsed_path).suffix.lower()
        if req_ext not in LOCAL_IMAGE_CONTENT_TYPES:
            self._json(403, {"error": "file type is not an allowed image"})
            return
        real_target = os.path.realpath(parsed_path)
        if not _is_path_within_roots(real_target, _local_image_allowed_roots()):
            self._json(403, {"error": "path is outside allowed roots"})
            return
        real_ext = pathlib.Path(real_target).suffix.lower()
        if real_ext not in LOCAL_IMAGE_CONTENT_TYPES:
            self._json(403, {"error": "file type is not an allowed image"})
            return
        if not os.path.exists(real_target):
            self._json(404, {"error": "image not found"})
            return
        if not os.path.isfile(real_target):
            self._json(403, {"error": "path is not a regular file"})
            return
        try:
            size = os.path.getsize(real_target)
        except OSError:
            self._json(404, {"error": "image not found"})
            return
        if size > MAX_LOCAL_IMAGE_BYTES:
            self._json(413, {"error": "image exceeds 25 MB limit"})
            return
        try:
            with open(real_target, "rb") as fh:
                body = fh.read()
        except FileNotFoundError:
            self._json(404, {"error": "image not found"})
            return
        except OSError:
            self._json(403, {"error": "image could not be read"})
            return
        extra_headers = None
        if real_ext == ".svg":
            extra_headers = {"Content-Security-Policy": _LOCAL_IMAGE_SVG_CSP}
        self._send(200, body, LOCAL_IMAGE_CONTENT_TYPES[real_ext], cache_control="private, max-age=60", extra_headers=extra_headers)

    def _get_session(self, encoded, after):
        try:
            source, key = _decode_session_id(encoded)
        except ValueError:
            self._json(400, {"error": "invalid session id"})
            return
        try:
            meta, items, total = _session_items(source, key, after)
        except LookupError:
            self._json(404, {"error": "session not found"})
            return
        self._json(200, {"meta": meta, "items": items, "total": total})

    def _get_session_diff(self, encoded):
        try:
            source, key = _decode_session_id(encoded)
        except ValueError:
            self._json(400, {"error": "invalid session id"})
            return
        try:
            diff_data = _session_git_diff(source, key)
        except LookupError:
            self._json(404, {"error": "session not found"})
            return
        self._json(200, diff_data)

    def _stream_session(self, encoded, after_raw):
        try:
            source, key = _decode_session_id(encoded)
        except ValueError:
            self._json(400, {"error": "invalid session id"})
            return
        try:
            cursor = max(0, int(after_raw))
        except (TypeError, ValueError):
            cursor = 0
        try:
            meta, items, total = _session_items(source, key, cursor)
        except LookupError:
            self._json(404, {"error": "session not found"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()

        def write_bytes(chunk):
            self.wfile.write(chunk)
            self.wfile.flush()

        def send_frame(ev_name, payload):
            frame = ("event: %s\ndata: %s\n\n" % (ev_name, json.dumps(payload, ensure_ascii=False))).encode("utf-8")
            write_bytes(frame)

        try:
            send_frame("items", {"meta": meta, "items": items, "total": total})
            cursor = total
            prev_status = meta.get("status")
            prev_approval_sig = tuple(
                p.get("request_id") for p in (meta.get("pending_approvals") or ())
            )
            prev_preview_sig = (
                meta.get("status_preview") or "",
                meta.get("status_preview_kind") or "",
                meta.get("status_preview_updated_at"),
            )
            prev_stats_sig = (
                (meta.get("stats") or {}).get("output_tokens"),
                meta.get("duration_s"),
                (meta.get("stats") or {}).get("tok_per_sec"),
            )
            last_ping = time.monotonic()
            while not _SHUTDOWN_EVENT.is_set():
                time.sleep(0.4)
                try:
                    meta, new_items, new_total = _session_items(source, key, cursor)
                except LookupError:
                    send_frame("end", {"reason": "missing"})
                    break
                cur_status = meta.get("status")
                cur_approval_sig = tuple(
                    p.get("request_id") for p in (meta.get("pending_approvals") or ())
                )
                cur_preview_sig = (
                    meta.get("status_preview") or "",
                    meta.get("status_preview_kind") or "",
                    meta.get("status_preview_updated_at"),
                )
                cur_stats_sig = (
                    (meta.get("stats") or {}).get("output_tokens"),
                    meta.get("duration_s"),
                    (meta.get("stats") or {}).get("tok_per_sec"),
                )
                if (
                    new_items
                    or cur_status != prev_status
                    or new_total != cursor
                    or cur_approval_sig != prev_approval_sig
                    or cur_preview_sig != prev_preview_sig
                    or cur_stats_sig != prev_stats_sig
                ):
                    send_frame("items", {"meta": meta, "items": new_items, "total": new_total})
                    cursor = new_total
                    if cur_status != prev_status and str(cur_status or "").strip().lower() in _BLOCKED_ESCALATION_STATUSES:
                        try:
                            _observe_blocked_status_transition(meta, prev_status=prev_status, async_dispatch=True)
                        except Exception:
                            pass
                    prev_status = cur_status
                    prev_approval_sig = cur_approval_sig
                    prev_preview_sig = cur_preview_sig
                    prev_stats_sig = cur_stats_sig
                    last_ping = time.monotonic()
                elif time.monotonic() - last_ping >= 10.0:
                    write_bytes(b": ping\n\n")
                    last_ping = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _stream_events(self):
        """Lightweight global SSE stream pushing sidebar status previews and thread prefs immediately."""
        sub_q = _SIDEBAR_SSE_HUB.subscribe()
        if sub_q is None:
            self._json(503, {"error": "too many concurrent event streams"})
            return
        try:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while not _SHUTDOWN_EVENT.is_set():
                try:
                    item = sub_q.get(timeout=10.0)
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if item is None:
                    break
                ev_name, payload = item
                frame = ("event: %s\ndata: %s\n\n" % (ev_name, json.dumps(payload, ensure_ascii=False))).encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            _SIDEBAR_SSE_HUB.unsubscribe(sub_q)

    def _stream_task_sse(self, snapshot, initial_out, next_off, truncated, q, unsub):
        """Stream one background task's snapshot then its output as SSE until done."""
        def _frame(event_name, payload):
            return ("event: %s\ndata: %s\n\n" % (event_name, json.dumps(payload, ensure_ascii=False))).encode("utf-8")

        try:
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(_frame("task", {
                "task": snapshot,
                "output": initial_out,
                "next_offset": next_off,
                "truncated": truncated,
            }))
            self.wfile.flush()
            if str(snapshot.get("status") or "") in _bg_tasks.TERMINAL_STATUSES:
                self.wfile.write(_frame("done", {"task": snapshot}))
                self.wfile.flush()
                return
            last_ping = time.monotonic()
            while not _SHUTDOWN_EVENT.is_set():
                try:
                    item = q.get(timeout=1.0)
                except queue.Empty:
                    if time.monotonic() - last_ping >= 15.0:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_ping = time.monotonic()
                    continue
                item_type = str((item or {}).get("type") or "")
                if item_type == "chunk":
                    self.wfile.write(_frame("chunk", item))
                    self.wfile.flush()
                    last_ping = time.monotonic()
                elif item_type == "done":
                    self.wfile.write(_frame("done", item))
                    self.wfile.flush()
                    break
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            try:
                unsub()
            except Exception:
                pass

    def _post_server_restart(self, payload):
        """POST /api/server/restart: Human or authenticated Den Lead only."""
        global _RESTART_IN_PROGRESS
        if DEMO_MODE:
            self._json(403, {"error": "Server restart is disabled in demo mode", "code": "demo_mode"})
            return
        caller = self._require_valid_caller()
        if caller is None:
            return
        if caller["kind"] == "human":
            pass
        elif caller["kind"] == "agent":
            if not caller.get("authenticated"):
                self._json(401, {
                    "error": "Server restart requires an authenticated Bearer token (Authorization: Bearer $WOLFEDEN_THREAD_TOKEN)",
                    "code": "auth_token_required",
                })
                return
            if str(caller.get("tier") or "").strip().lower() != "den_lead":
                self._json(403, {
                    "error": "Server restart is restricted to Human/CEO or Den Lead",
                    "code": "restart_forbidden",
                })
                return
        else:
            self._json(403, {"error": "unauthorized caller", "code": "unauthorized"})
            return
        force = payload.get("force", False)
        if not isinstance(force, bool):
            self._json(400, {"error": "force must be a boolean"})
            return
        drain_timeout_s = payload.get("drain_timeout_s", 15)
        if isinstance(drain_timeout_s, bool) or not isinstance(drain_timeout_s, (int, float)):
            self._json(400, {"error": "drain_timeout_s must be a number"})
            return
        drain_timeout_s = float(drain_timeout_s)
        if not (0 < drain_timeout_s <= 120):
            self._json(400, {"error": "drain_timeout_s must be greater than 0 and at most 120"})
            return
        active_ids = _collect_active_restart_runs()
        if active_ids and not force:
            self._json(409, {
                "error": "active runs in progress",
                "code": "active_runs_in_progress",
                "active_run_ids": active_ids,
                "hint": "retry with force=true or wait for runs to finish",
            })
            return
        # The lock stays held for the life of the process: a second restart
        # request while the timer is pending is a conflict, not a re-schedule.
        if not _RESTART_LOCK.acquire(blocking=False):
            self._json(409, {"error": "server restart already in progress", "code": "restart_in_progress"})
            return
        try:
            _SIDEBAR_SSE_HUB.publish("server_restarting", {
                "pid": os.getpid(),
                "active_runs_at_restart": active_ids,
                "force": force,
                "drain_timeout_s": drain_timeout_s,
            })
        except Exception:
            pass
        try:
            _schedule_server_restart(
                drain_timeout_s=drain_timeout_s, active_run_ids=active_ids, force=force
            )
        except Exception:
            _RESTART_LOCK.release()
            _RESTART_IN_PROGRESS = False
            self._json(500, {"error": "could not schedule restart"})
            return
        self._json(202, {
            "ok": True,
            "restarting": True,
            "pid": os.getpid(),
            "active_runs_at_restart": active_ids,
        })

    def do_POST(self):
        try:
            self._handle_post()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            self.log_message("POST %s failed: %r", self.path, exc)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def do_PATCH(self):
        try:
            path, parts, query = self._route()
            if path == "/api/config" and len(parts) == 2:
                if DEMO_MODE:
                    self._json(403, {"error": "read-only in demo mode"})
                    return
                try:
                    payload = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                self._post_config(payload)
                return
            if len(parts) == 3 and parts[:2] == ["api", "tasks"]:
                try:
                    payload = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                try:
                    task = _update_task(parts[2], payload)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                except LookupError:
                    self._json(404, {"error": "task not found"})
                    return
                self._json(200, {"ok": True, "task": task})
                return
            if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
                caller = self._require_valid_caller()
                if caller is None:
                    return
                try:
                    payload = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                st_p, body_p = _session_ops.patch_session(parts[2], payload, caller=caller, srv=sys.modules[__name__])
                if st_p == 200:
                    _invalidate_sessions_cache()
                self._json(st_p, body_p)
                return
            if path == "/api/den-lead" and len(parts) == 2:
                if DEMO_MODE:
                    self._json(403, {"error": "read-only in demo mode"})
                    return
                caller = self._require_valid_caller()
                if caller is None:
                    return
                if caller["kind"] != "human":
                    self._json(403, {
                        "error": "Updating Den Lead configuration is restricted to Human/CEO",
                        "code": "human_approval_required",
                    })
                    return
                try:
                    payload = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                old_tid = str((_projects.load_den_lead() or {}).get("thread_id") or "").strip()
                try:
                    updated_dl = _projects.update_den_lead(payload)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                _sync_den_lead_tokens(
                    old_tid,
                    updated_dl.get("thread_id") or "",
                    alpha_handle=updated_dl.get("alpha_handle") or "",
                )
                _invalidate_sessions_cache()
                self._json(200, {"ok": True, "den_lead": _enrich_den_lead(updated_dl)})
                return
            if len(parts) == 3 and parts[:2] == ["api", "projects"]:
                caller = self._require_valid_caller()
                if caller is None:
                    return
                if caller["kind"] != "human" and caller["tier"] != "den_lead":
                    self._json(403, {
                        "error": "Project configuration updates are restricted to Human/CEO",
                        "code": "human_only",
                    })
                    return
                try:
                    payload = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                if caller["tier"] == "den_lead":
                    if "model_stack_id" in payload:
                        self._json(403, {
                            "error": "Den Lead cannot mutate model_stack_id directly; submit a stack proposal instead",
                            "code": "human_approval_required",
                        })
                        return
                    if "isolation_mode" in payload and str(payload.get("isolation_mode") or "").strip().lower() == "advisory":
                        self._json(403, {
                            "error": "Relaxing project isolation_mode to advisory requires Human/CEO approval",
                            "code": "human_approval_required",
                        })
                        return
                    existing_proj = _projects.get_project(parts[2])
                    if existing_proj is not None and isinstance(payload.get("permission_delegation"), dict):
                        cur_mode = str(((existing_proj.get("permission_delegation") or {}).get("mode") or "beta_delegated")).strip().lower()
                        req_mode = str(payload["permission_delegation"].get("mode") or cur_mode).strip().lower()
                        if cur_mode == "human_only" and req_mode != "human_only":
                            self._json(403, {
                                "error": "Relaxing a human_only project's permission delegation requires Human/CEO approval",
                                "code": "human_approval_required",
                            })
                            return
                try:
                    proj, st_proj = _projects.update_project(parts[2], payload)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                except LookupError:
                    self._json(404, {"error": "project not found"})
                    return
                self._json(200, {
                    "ok": True,
                    "project": proj,
                    "projects": _projects.enrich_projects(st_proj, _list_sessions()),
                    "thread_projects": st_proj["thread_projects"],
                })
                return
            if len(parts) == 5 and parts[:2] == ["api", "projects"] and parts[3] == "packs":
                if DEMO_MODE:
                    self._json(403, {"error": "read-only in demo mode"})
                    return
                caller = self._require_valid_caller()
                if caller is None:
                    return
                if caller["kind"] != "human" and caller["tier"] != "den_lead":
                    self._json(403, {
                        "error": "Project pack updates are restricted to Human/CEO",
                        "code": "human_only",
                    })
                    return
                try:
                    payload = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                if caller["tier"] == "den_lead" and "model_stack_id" in payload:
                    self._json(403, {
                        "error": "Den Lead cannot mutate pack model_stack_id directly",
                        "code": "human_approval_required",
                    })
                    return
                try:
                    pack, proj, st_proj = _projects.update_project_pack(
                        urllib.parse.unquote(parts[2]), urllib.parse.unquote(parts[4]), payload
                    )
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                except LookupError as exc:
                    self._json(404, {"error": str(exc)})
                    return
                self._json(200, {
                    "ok": True,
                    "pack": pack,
                    "project": proj,
                    "projects": _projects.enrich_projects(st_proj, _list_sessions()),
                    "thread_projects": st_proj["thread_projects"],
                })
                return
            if len(parts) == 3 and parts[:2] == ["api", "schedules"]:
                try:
                    payload = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                try:
                    sched_obj = _get_cron_scheduler().update_schedule(parts[2], payload)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                except LookupError:
                    self._json(404, {"error": "schedule not found"})
                    return
                self._json(200, {"ok": True, "schedule": sched_obj})
                return
            if path == "/api/janitor/config" and len(parts) == 3:
                if DEMO_MODE:
                    self._json(403, {"error": "Janitor config cannot be changed in demo mode"})
                    return
                try:
                    payload = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                try:
                    _get_cron_scheduler()
                    cfg_obj = _get_janitor_service().update_config(payload)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                except RuntimeError as exc:
                    self._json(500, {"error": str(exc)})
                    return
                status_obj = _get_janitor_service().get_status(audit_limit=10)
                self._json(200, {"ok": True, "config": cfg_obj, "schedule": status_obj.get("schedule")})
                return
            if len(parts) == 3 and parts[:2] == ["api", "beads"]:
                try:
                    payload = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                bead_id = urllib.parse.unquote(parts[2])
                pid = payload.get("project_id") or query.get("project_id", [""])[0]
                ctx = self._resolve_beads_context(
                    pid,
                    mutate=True,
                    untrusted_cwd=payload.get("project_cwd") or payload.get("cwd"),
                )
                if ctx is None:
                    return
                client = _beads_store.BeadsClient(allowed_roots=ctx["allowed_roots"])
                issue_type = payload.get("issue_type") or payload.get("type")
                parent = payload.get("parent") or payload.get("parent_id") or payload.get("epic_id")
                bd_fields = (
                    "status", "assignee", "notes", "priority", "title", "description",
                    "add_labels", "remove_labels", "issue_type", "type",
                    "parent", "parent_id", "epic_id",
                )
                has_bd_field = any(key in payload for key in bd_fields)
                if "pack_id" in payload and not has_bd_field:
                    # pack_id-only PATCH: a link-store write, no bd call needed.
                    store = _beads_store.TaskLinkStore(ctx["project_id"], state_dir=_projects._resolve_projects_dir())
                    try:
                        link = store.set_pack(bead_id, payload.get("pack_id"))
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                        return
                    self._json(200, {
                        "ok": True, "project_id": ctx["project_id"],
                        "bead_id": bead_id, "link": link,
                    })
                    return
                try:
                    res = client.update_bead(
                        ctx["project_cwd"], bead_id,
                        status=payload.get("status"), assignee=payload.get("assignee"),
                        notes=payload.get("notes"), priority=payload.get("priority"),
                        title=payload.get("title"), description=payload.get("description"),
                        add_labels=payload.get("add_labels"), remove_labels=payload.get("remove_labels"),
                        issue_type=issue_type, parent=parent,
                    )
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                if res.get("ok") and "pack_id" in payload:
                    store = _beads_store.TaskLinkStore(ctx["project_id"], state_dir=_projects._resolve_projects_dir())
                    try:
                        store.set_pack(bead_id, payload.get("pack_id"))
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                        return
                self._send_beads_result(res, extra={"project_id": ctx["project_id"]})
                return
            self._json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            self.log_message("PATCH %s failed: %r", self.path, exc)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def do_PUT(self):
        try:
            path, parts, _query = self._route()
            if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "memory":
                if DEMO_MODE:
                    self._json(403, {"error": "read-only in demo mode"})
                    return
                try:
                    payload = self._read_json_body()
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                proj = _projects.get_project(urllib.parse.unquote(parts[2]))
                if proj is None:
                    self._json(404, {"error": "project not found"})
                    return
                content = payload.get("content")
                if not isinstance(content, str):
                    self._json(400, {"error": "content must be a string"})
                    return
                try:
                    mem = _memory.save_project_memory(
                        proj["id"],
                        content,
                        budget=payload.get("budget"),
                        force=bool(payload.get("force", False)),
                        root_cwd=proj.get("root_cwd") or proj.get("cwd"),
                        projects_dir=_projects._resolve_projects_dir(),
                    )
                except _memory.BudgetExceededError as exc:
                    self._json(422, {
                        "error": str(exc),
                        "code": "BUDGET_EXCEEDED",
                        "tokens": exc.tokens,
                        "budget": exc.budget,
                        "overflow": exc.overflow,
                    })
                    return
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                self._json(200, {"ok": True, **mem})
                return
            self._json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            self.log_message("PUT %s failed: %r", self.path, exc)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def do_DELETE(self):
        try:
            path, parts, query = self._route()
            if path == "/api/permissions/allow" and len(parts) == 3:
                try:
                    payload = self._read_json_body(max_bytes=1_000_000)
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid or oversized JSON body"})
                    return
                self._handle_permissions_remove(payload)
                return
            if len(parts) == 3 and parts[:2] == ["api", "tasks"]:
                try:
                    _delete_task(parts[2])
                except LookupError:
                    self._json(404, {"error": "task not found"})
                    return
                self._json(200, {"ok": True, "id": parts[2]})
                return
            if len(parts) == 3 and parts[:2] == ["api", "profiles"]:
                try:
                    state = _providers.delete_profile(parts[2])
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                except LookupError:
                    self._json(404, {"error": "profile not found"})
                    return
                self._json(200, {"ok": True, **state})
                return
            if len(parts) == 3 and parts[:2] == ["api", "alphas"]:
                try:
                    removed = _council.delete_alpha(parts[2])
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                except LookupError:
                    self._json(404, {"error": "alpha not found"})
                    return
                self._json(200, {"ok": True, "deleted": removed, "alphas": _council.list_alphas()})
                return
            if (
                len(parts) == 6
                and parts[:2] == ["api", "projects"]
                and parts[3:5] == ["permissions", "rules"]
            ):
                if DEMO_MODE:
                    self._json(403, {"error": "read-only in demo mode"})
                    return
                caller = self._require_valid_caller()
                if caller is None:
                    return
                if caller["tier"] in ("beta", "pup"):
                    self._json(403, {
                        "error": "Only Human/CEO or Project Alpha may revoke project permission rules",
                        "code": "alpha_only",
                    })
                    return
                pid = urllib.parse.unquote(parts[2])
                rule_id = urllib.parse.unquote(parts[5])
                if caller["tier"] == "alpha" and caller["project_id"] and caller["project_id"] != pid:
                    self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                    return
                proj_del = _projects.get_project(pid)
                if proj_del is None:
                    self._json(404, {"error": "project not found"})
                    return
                if caller["tier"] == "den_lead":
                    ok_auth, err_code, err_msg = _permissions.can_agent_approve_project_request(
                        proj_del, caller, {"permission_tier": 2, "human_only": False}, action="allow_for_project"
                    )
                    if not ok_auth:
                        self._json(403, {"error": err_msg, "code": err_code})
                        return
                try:
                    res = _permissions.revoke_project_permission_rule(
                        pid,
                        rule_id,
                        actor_thread_id=caller.get("thread_id") or "",
                        actor_tier=caller.get("tier") or "human",
                        actor_handle=caller.get("alpha_handle") or "",
                        projects_dir=_projects._resolve_projects_dir(),
                    )
                except LookupError:
                    self._json(404, {"error": "permission rule not found"})
                    return
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                self._json(200, res)
                return
            if len(parts) == 3 and parts[:2] == ["api", "projects"]:
                caller = self._require_valid_caller()
                if caller is None:
                    return
                if caller["kind"] != "human":
                    code_del = "human_approval_required" if caller["tier"] == "den_lead" else "human_only"
                    self._json(403, {
                        "error": "Deleting projects is restricted to Human/CEO",
                        "code": code_del,
                    })
                    return
                try:
                    removed, st_proj = _projects.delete_project(parts[2])
                except LookupError:
                    self._json(404, {"error": "project not found"})
                    return
                self._json(200, {
                    "ok": True,
                    "deleted": removed,
                    "projects": _projects.enrich_projects(st_proj, _list_sessions()),
                    "thread_projects": st_proj["thread_projects"],
                })
                return
            if len(parts) == 5 and parts[:2] == ["api", "projects"] and parts[3] == "packs":
                if DEMO_MODE:
                    self._json(403, {"error": "read-only in demo mode"})
                    return
                caller = self._require_valid_caller()
                if caller is None:
                    return
                if caller["kind"] != "human":
                    code_pack_del = "human_approval_required" if caller["tier"] == "den_lead" else "human_only"
                    self._json(403, {
                        "error": "Deleting project packs is restricted to Human/CEO",
                        "code": code_pack_del,
                    })
                    return
                body_del = {}
                try:
                    if int(self.headers.get("Content-Length") or 0) > 0:
                        parsed_del = self._read_json_body()
                        if isinstance(parsed_del, dict):
                            body_del = parsed_del
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
                force_flag = query.get("force", [""])[0] or body_del.get("force") or ""
                force_del = str(force_flag).strip().lower() in ("1", "true", "yes")
                reassign_del = str(
                    query.get("reassign_to_pack_id", [""])[0]
                    or body_del.get("reassign_to_pack_id")
                    or ""
                ).strip() or None
                running_ids = [
                    str(s.get("id") or "")
                    for s in _list_sessions()
                    if str(s.get("status") or "").lower() == "running" and s.get("id")
                ]
                try:
                    removed_pack, proj_pack, st_proj_pack = _projects.delete_project_pack(
                        urllib.parse.unquote(parts[2]),
                        urllib.parse.unquote(parts[4]),
                        force=force_del,
                        reassign_to_pack_id=reassign_del,
                        active_running_thread_ids=running_ids,
                    )
                except _projects.PackDeleteBlockedError as exc:
                    self._json(409, {
                        "error": str(exc),
                        "code": exc.code,
                        "running_thread_ids": exc.running_thread_ids,
                    })
                    return
                except LookupError as exc:
                    self._json(404, {"error": str(exc)})
                    return
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                self._json(200, {
                    "ok": True,
                    "deleted_pack": removed_pack,
                    "project": proj_pack,
                    "projects": _projects.enrich_projects(st_proj_pack, _list_sessions()),
                    "thread_projects": st_proj_pack["thread_projects"],
                })
                return
            if len(parts) == 3 and parts[:2] == ["api", "schedules"]:
                try:
                    _get_cron_scheduler().delete_schedule(parts[2])
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                except LookupError:
                    self._json(404, {"error": "schedule not found"})
                    return
                self._json(200, {"ok": True, "id": parts[2]})
                return
            if len(parts) == 4 and parts[:3] == ["api", "usage", "overage"]:
                try:
                    _delete_overage_entry(parts[3])
                except LookupError:
                    self._json(404, {"error": "overage entry not found"})
                    return
                self._json(200, {"ok": True, "id": parts[3]})
                return
            if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "pr":
                if DEMO_MODE:
                    self._json(403, {"error": "PR bindings cannot be modified in demo mode"})
                    return
                tid = _validate_thread_id(urllib.parse.unquote(parts[2]))
                if not tid:
                    self._json(400, {"error": "invalid session id"})
                    return
                if not self._authorize_pr_route(tid, mutate=True):
                    return
                try:
                    removed = _get_pr_monitor().unbind(tid)
                except LookupError:
                    self._json(404, {"error": "no PR bound to session"})
                    return
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                self._json(200, {"ok": True, "unbound": True, "thread_id": tid, "binding": removed})
                return
            if len(parts) == 5 and parts[:2] == ["api", "beads"] and parts[3] == "deps":
                bead_id = urllib.parse.unquote(parts[2])
                depends_on_id = urllib.parse.unquote(parts[4])
                ctx = self._resolve_beads_context(
                    query.get("project_id", [""])[0],
                    mutate=True,
                    untrusted_cwd=query.get("project_cwd", [""])[0] or query.get("cwd", [""])[0],
                )
                if ctx is None:
                    return
                client = _beads_store.BeadsClient(allowed_roots=ctx["allowed_roots"])
                try:
                    res = client.remove_dep(ctx["project_cwd"], bead_id, depends_on_id)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                self._send_beads_result(res, extra={"project_id": ctx["project_id"]})
                return
            if len(parts) == 6 and parts[:2] == ["api", "beads"] and parts[3] == "links" and parts[4] == "threads":
                bead_id = urllib.parse.unquote(parts[2])
                thread_id = urllib.parse.unquote(parts[5])
                ctx = self._resolve_beads_context(
                    query.get("project_id", [""])[0],
                    mutate=True,
                    untrusted_cwd=query.get("project_cwd", [""])[0] or query.get("cwd", [""])[0],
                )
                if ctx is None:
                    return
                store = _beads_store.TaskLinkStore(ctx["project_id"], state_dir=_projects._resolve_projects_dir())
                try:
                    link = store.unlink_thread(bead_id, thread_id)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                self._json(200, {
                    "ok": True,
                    "project_id": ctx["project_id"],
                    "bead_id": bead_id,
                    "thread_id": thread_id,
                    "link": link,
                })
                return
            self._json(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as exc:
            self.log_message("DELETE %s failed: %r", self.path, exc)
            try:
                self._json(500, {"error": "internal error"})
            except Exception:
                pass

    def _handle_post(self):
        path, parts, query = self._route()
        if path in ("/api/update", "/api/update/apply"):
            self._post_update()
            return
        if path == "/api/recall/reindex" and len(parts) == 3:
            try:
                content_len = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                content_len = 0
            body_r = {}
            if content_len > 0:
                try:
                    body_r = self._read_json_body(max_bytes=100_000)
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
            res = _run_recall_reindex(force=bool(body_r.get("force", False)))
            self._json(200, res)
            return
        if path == "/api/memory/sync" and len(parts) == 3:
            if DEMO_MODE:
                self._json(403, {"error": "Memory sync is disabled in demo mode"})
                return
            try:
                content_len = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                content_len = 0
            body_m = {}
            if content_len > 0:
                try:
                    body_m = self._read_json_body(max_bytes=100_000)
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
            self._json(200, _memory.sync_memory_to_providers(dry_run=bool(body_m.get("dry_run", False))))
            return
        if len(parts) == 4 and parts[:2] == ["api", "schedules"] and parts[3] == "run":
            if DEMO_MODE:
                self._json(403, {"error": "Schedules cannot be executed in demo mode"})
                return
            try:
                res = _get_cron_scheduler().execute_schedule(parts[2], manual=True)
            except LookupError:
                self._json(404, {"error": "schedule not found"})
                return
            except Exception as exc:
                self._json(500, {"error": str(exc)})
                return
            self._json(200, res)
            return
        if path == "/api/janitor/run" and len(parts) == 3:
            if DEMO_MODE:
                self._json(403, {"error": "Janitor cannot be executed in demo mode"})
                return
            body_j = {}
            try:
                clen = int(self.headers.get("Content-Length", "0") or 0)
            except (TypeError, ValueError):
                clen = 0
            if clen > 0:
                try:
                    body_j = self._read_json_body(max_bytes=100_000)
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
            if not isinstance(body_j, dict):
                self._json(400, {"error": "JSON object body required"})
                return
            dry_run_arg = body_j.get("dry_run")
            if dry_run_arg is not None and not isinstance(dry_run_arg, bool):
                self._json(400, {"error": "dry_run must be a boolean"})
                return
            overrides = body_j.get("overrides")
            try:
                res = _get_janitor_service().run_tick(
                    dry_run=dry_run_arg,
                    trigger="manual",
                    overrides=overrides,
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except Exception as exc:
                self._json(500, {"error": str(exc)})
                return
            try:
                _SIDEBAR_SSE_HUB.publish("janitor_run", {
                    "run_id": res.get("run_id"),
                    "dry_run": res.get("dry_run"),
                    "summary": res.get("summary"),
                })
            except Exception:
                pass
            status_code = 409 if res.get("status") == "already_running" else 200
            self._json(status_code, res)
            return
        if len(parts) == 6 and parts[:2] == ["api", "sessions"] and parts[3] == "checkpoints" and parts[5] == "restore":
            if DEMO_MODE:
                self._json(403, {"error": "Checkpoint restore is disabled in demo mode"})
                return
            try:
                source, key = _decode_session_id(parts[2])
            except ValueError:
                self._json(400, {"error": "invalid session id"})
                return
            sid = "%s:%s" % (source, key)
            try:
                res = _checkpoints.restore_checkpoint(sid, parts[4])
            except LookupError as exc:
                self._json(404, {"error": str(exc)})
                return
            except Exception as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, res)
            return
        if path == "/api/tasks/sync":
            self._json(200, _sync_tasks_from_prs())
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "delete":
            try:
                _delete_task(parts[2])
            except LookupError:
                self._json(404, {"error": "task not found"})
                return
            self._json(200, {"ok": True, "id": parts[2]})
            return
        if len(parts) == 5 and parts[:3] == ["api", "usage", "overage"] and parts[4] == "delete":
            try:
                _delete_overage_entry(parts[3])
            except LookupError:
                self._json(404, {"error": "overage entry not found"})
                return
            self._json(200, {"ok": True, "id": parts[3]})
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "stop":
            self._post_stop(parts[2])
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "approvals":
            if DEMO_MODE:
                self._json(403, {"error": "Approvals cannot be answered in demo mode"})
                return
            self._json(400, {"error": "invalid request id"})
            return
        if len(parts) == 5 and parts[:2] == ["api", "sessions"] and parts[3] == "approvals":
            if DEMO_MODE:
                self._json(403, {"error": "Approvals cannot be answered in demo mode"})
                return
            try:
                payload = self._read_json_body(max_bytes=1_000_000)
            except (ValueError, UnicodeDecodeError):
                self._json(400, {"error": "invalid or oversized JSON body"})
                return
            self._post_approval(parts[2], parts[4], payload)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "compact":
            try:
                content_len = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                content_len = 0
            if content_len > 0:
                try:
                    payload = self._read_json_body(max_bytes=1_000_000)
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid or oversized JSON body"})
                    return
            else:
                payload = {}
            self._post_compact(parts[2], payload)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "clear":
            caller = self._require_valid_caller()
            if caller is None:
                return
            try:
                content_len = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                content_len = 0
            if content_len > 0:
                try:
                    payload = self._read_json_body(max_bytes=1_000_000)
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid or oversized JSON body"})
                    return
            else:
                payload = {}
            st_c, body_c = _session_ops.clear_session(parts[2], payload, caller=caller, srv=sys.modules[__name__])
            if st_c in (200, 202):
                _invalidate_sessions_cache()
            self._json(st_c, body_c)
            return
        # Background-task and restart routes sit before the generic body read so
        # they can demand a strict body (start) or tolerate a missing one (stop,
        # restart) without tripping the kanban routes' 400.
        if path == "/api/tasks/start" and len(parts) == 3:
            if DEMO_MODE:
                self._json(403, {"error": "Background tasks cannot be started in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            try:
                payload = self._read_json_body()
            except (ValueError, UnicodeDecodeError):
                self._json(400, {"error": "invalid JSON body"})
                return
            try:
                task = _get_bg_tasks().start_task(payload, caller=caller, srv=sys.modules[__name__])
            except _bg_tasks.TaskError as exc:
                self._json(exc.status, exc.to_body())
                return
            self._json(202, {"ok": True, "task": task})
            return
        if len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "stop":
            try:
                content_len_s = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                content_len_s = 0
            if content_len_s > 0:
                try:
                    self.rfile.read(min(content_len_s, 100_000))
                except OSError:
                    pass
            if DEMO_MODE:
                self._json(403, {"error": "Background tasks cannot be stopped in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            try:
                task = _get_bg_tasks().stop_task(
                    urllib.parse.unquote(parts[2]), caller=caller, srv=sys.modules[__name__]
                )
            except _bg_tasks.TaskError as exc:
                self._json(exc.status, exc.to_body())
                return
            self._json(200, {"ok": True, "task": task})
            return
        if path == "/api/server/restart" and len(parts) == 3:
            try:
                content_len = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                content_len = 0
            payload_r = {}
            if content_len > 0:
                try:
                    payload_r = self._read_json_body(max_bytes=100_000)
                except (ValueError, UnicodeDecodeError):
                    self._json(400, {"error": "invalid JSON body"})
                    return
            self._post_server_restart(payload_r)
            return
        max_body = 12_000_000 if path == "/api/uploads" else 1_000_000
        try:
            payload = self._read_json_body(max_bytes=max_body)
        except (ValueError, UnicodeDecodeError):
            self._json(400, {"error": "invalid or oversized JSON body"})
            return
        if path == "/api/memory" and len(parts) == 2:
            if DEMO_MODE:
                self._json(403, {"error": "Memory editing is disabled in demo mode"})
                return
            try:
                if "kind" in payload:
                    st = _memory.save_memory_doc(
                        payload.get("kind"),
                        payload.get("content", ""),
                        budget=payload.get("budget"),
                        force=bool(payload.get("force", False)),
                        auto_sync=bool(payload.get("auto_sync", False)),
                    )
                else:
                    st = _memory.update_budgets(
                        user_budget=payload.get("user_budget"),
                        memory_budget=payload.get("memory_budget"),
                    )
            except _memory.BudgetExceededError as exc:
                self._json(422, {
                    "error": str(exc),
                    "code": "BUDGET_EXCEEDED",
                    "kind": exc.kind,
                    "tokens": exc.tokens,
                    "budget": exc.budget,
                    "overflow": exc.overflow,
                })
                return
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, {"ok": True, **st})
            return
        if path == "/api/skills/proposals" and len(parts) == 3:
            if DEMO_MODE:
                self._json(403, {"error": "Skill proposals are disabled in demo mode"})
                return
            try:
                prop = _curator.create_proposal(
                    name=str(payload.get("name") or ""),
                    description=str(payload.get("description") or ""),
                    content=str(payload.get("content") or ""),
                    reason=str(payload.get("reason") or ""),
                    source_session_id=str(payload.get("source_session_id") or ""),
                    proposed_by=str(payload.get("proposed_by") or "agent"),
                    repo_dir=ROOT,
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(201, {"ok": True, "proposal": prop})
            return
        if len(parts) == 5 and parts[:3] == ["api", "skills", "proposals"] and parts[4] == "approve":
            if DEMO_MODE:
                self._json(403, {"error": "Skill approval is disabled in demo mode"})
                return
            try:
                edited = payload.get("content") if "content" in payload else None
                prop = _curator.approve_proposal(
                    parts[3],
                    edited_content=edited,
                    repo_dir=ROOT,
                    run_sync=bool(payload.get("sync", True)),
                )
            except LookupError as exc:
                self._json(404, {"error": str(exc)})
                return
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            _invalidate_skills_audit_cache()
            self._json(200, {"ok": True, "proposal": prop})
            return
        if len(parts) == 5 and parts[:3] == ["api", "skills", "proposals"] and parts[4] == "reject":
            try:
                prop = _curator.reject_proposal(parts[3], reason=str(payload.get("reason") or ""))
            except LookupError as exc:
                self._json(404, {"error": str(exc)})
                return
            _invalidate_skills_audit_cache()
            self._json(200, {"ok": True, "proposal": prop})
            return
        if path == "/api/schedules" and len(parts) == 2:
            if DEMO_MODE:
                self._json(403, {"error": "Schedules cannot be created in demo mode"})
                return
            try:
                sched_obj = _get_cron_scheduler().create_schedule(payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(201, {"ok": True, "schedule": sched_obj})
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "checkpoints":
            if DEMO_MODE:
                self._json(403, {"error": "Checkpoints are disabled in demo mode"})
                return
            try:
                source, key = _decode_session_id(parts[2])
                meta, _items, _total = _session_items(source, key, 0)
            except ValueError:
                self._json(400, {"error": "invalid session id"})
                return
            except LookupError:
                self._json(404, {"error": "session not found"})
                return
            cp_cwd = str(payload.get("cwd") or meta.get("cwd") or "").strip()
            cp_obj = _checkpoints.capture_checkpoint(
                meta["id"],
                cp_cwd,
                prompt_preview=str(payload.get("prompt_preview") or ""),
                label=str(payload.get("label") or "Manual checkpoint"),
            )
            if cp_obj is None:
                self._json(409, {"error": "Working directory is not inside a Git repository"})
                return
            self._json(201, {"ok": True, "checkpoint": cp_obj})
            return
        if path == "/api/permissions/allow" and len(parts) == 3:
            self._handle_permissions_allow(payload)
            return
        if path == "/api/permissions/remove" and len(parts) == 3:
            self._handle_permissions_remove(payload)
            return
        if path == "/api/usage/overage":
            try:
                entry = _add_overage_entry(payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(201, {"ok": True, "entry": entry})
            return
        if path == "/api/tasks":
            try:
                task = _create_task(payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(201, {"ok": True, "task": task})
            return
        if len(parts) == 3 and parts[:2] == ["api", "tasks"]:
            try:
                task = _update_task(parts[2], payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except LookupError:
                self._json(404, {"error": "task not found"})
                return
            self._json(200, {"ok": True, "task": task})
            return
        if path == "/api/uploads":
            try:
                saved = _save_image_upload(payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except OSError as exc:
                self._json(500, {"error": "could not store upload: %s" % exc})
                return
            self._json(201, saved)
            return
        if path == "/api/setup/recommend":
            try:
                hw_arg = payload.get("hardware")
                if DEMO_MODE and not hw_arg:
                    hw_arg = _demo_data.DEMO_HARDWARE
                rec = _recommender.recommend_pack_config(
                    workload=payload.get("workload", "medium"),
                    budget_amount=float(payload.get("budget_amount", 50.0) or 0.0),
                    budget_period=payload.get("budget_period", "monthly"),
                    preferred_cloud=payload.get("preferred_cloud", "auto"),
                    hardware=hw_arg,
                    refresh_remote=bool(payload.get("refresh_remote", False)),
                )
            except (ValueError, TypeError) as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, rec)
            return
        if path == "/api/ccr/sync":
            try:
                models_arg = payload.get("models")
                if models_arg is None:
                    models_arg = []
                res = _ccr_mgr.sync_models_to_ccr(
                    models=models_arg,
                    provider_name=str(payload.get("provider_name") or "OpenRouter"),
                    profile_slots=payload.get("profile_slots"),
                    profile_name=payload.get("profile_name"),
                )
            except FileNotFoundError as exc:
                self._json(404, {"error": str(exc)})
                return
            except (ValueError, RuntimeError) as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, res)
            return
        if path == "/api/ccr/providers":
            try:
                res = _ccr_mgr.upsert_ccr_provider(payload)
            except FileNotFoundError as exc:
                self._json(404, {"error": str(exc)})
                return
            except (ValueError, RuntimeError) as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, res)
            return
        if path == "/api/profiles":
            try:
                state = _providers.save_profile(payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            # The pack/priority config feeds the spend-guard chain evaluation.
            _clear_spend_guard_cache()
            self._json(200, {"ok": True, **state})
            return
        if path == "/api/profiles/active":
            try:
                state = _providers.set_active_profile(
                    profile_id=payload.get("profile_id"),
                    view_mode=payload.get("view_mode"),
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            _clear_spend_guard_cache()
            self._json(200, {"ok": True, **state})
            return
        if path == "/api/profiles/reorder":
            try:
                state = _providers.reorder_profiles(payload.get("order"))
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            _clear_spend_guard_cache()
            self._json(200, {"ok": True, **state})
            return
        if path == "/api/profiles/failover-policy":
            try:
                state = _providers.update_failover_policy(payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            _clear_spend_guard_cache()
            self._json(200, {"ok": True, **state})
            return
        if len(parts) == 4 and parts[:2] == ["api", "profiles"] and parts[3] == "toggle":
            try:
                state = _providers.set_profile_enabled(parts[2], bool(payload.get("enabled", True)))
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            _clear_spend_guard_cache()
            self._json(200, {"ok": True, **state})
            return
        if path == "/api/failover/trigger":
            try:
                res = _trigger_pack_failover(
                    reason=str(payload.get("reason") or "Manual priority failover"),
                    source_session_id=payload.get("source_session_id"),
                    manual=True,
                )
            except Exception as exc:
                self._json(500, {"error": "failover failed: %s" % exc})
                return
            self._json(200, res)
            return
        if path == "/api/failover/return":
            try:
                res = _return_from_failover(handoff_back=bool(payload.get("handoff_back", False)))
            except Exception as exc:
                self._json(500, {"error": "failover return failed: %s" % exc})
                return
            self._json(200, res)
            return
        if len(parts) == 4 and parts[:2] == ["api", "profiles"] and parts[3] == "delete":
            try:
                state = _providers.delete_profile(parts[2])
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except LookupError:
                self._json(404, {"error": "profile not found"})
                return
            self._json(200, {"ok": True, **state})
            return
        if path == "/api/alphas":
            try:
                alpha = _council.upsert_alpha(payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            # A self-registering Alpha names its own thread (WOLFEDEN_THREAD_ID) so the sidebar follows the roster.
            thread_title = None
            if payload.get("thread_id"):
                try:
                    thread_title = _set_thread_title(payload.get("thread_id"), "🐺 %s" % alpha["name"])
                except OSError:
                    thread_title = None
            self._json(200, {"ok": True, "alpha": alpha, "alphas": _council.list_alphas(), "thread_title": thread_title})
            return
        if len(parts) == 4 and parts[:2] == ["api", "alphas"] and parts[3] == "delete":
            try:
                removed = _council.delete_alpha(parts[2])
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except LookupError:
                self._json(404, {"error": "alpha not found"})
                return
            self._json(200, {"ok": True, "deleted": removed, "alphas": _council.list_alphas()})
            return
        if path == "/api/councils/context/draft":
            if DEMO_MODE:
                self._json(200, {
                    "ok": True,
                    "context": "## Workspace\n- Directory: ~/projects/acme-api (branch: main)\n- Working tree: (clean)",
                    "sources": ["workspace:main"],
                    "cwd": str(payload.get("cwd") or "~/projects/acme-api"),
                    "project_id": str(payload.get("project_id") or ""),
                })
                return
            draft = _draft_council_context(
                cwd=payload.get("cwd") or "",
                project_id=payload.get("project_id") or "",
                session_ids=payload.get("session_ids"),
            )
            self._json(200, {"ok": True, **draft})
            return
        if path == "/api/councils":
            try:
                c_payload = dict(payload)
                if not str(c_payload.get("cwd") or "").strip():
                    c_payload["cwd"] = _get_default_cwd()
                raw_origin = str(c_payload.get("origin_thread_id") or "").strip()
                if not raw_origin:
                    ctx_sids = c_payload.get("context_session_ids")
                    if isinstance(ctx_sids, (list, tuple)) and ctx_sids:
                        raw_origin = str(ctx_sids[0] or "").strip()
                valid_origin = _validate_thread_id(raw_origin) if raw_origin else None
                c_payload["origin_thread_id"] = valid_origin or ""
                auto_ctx = c_payload.get("auto_context", True)
                if c_payload.get("context") is None and auto_ctx is not False and not DEMO_MODE:
                    draft = _draft_council_context(
                        cwd=c_payload.get("cwd") or "",
                        project_id=c_payload.get("project_id") or "",
                        session_ids=c_payload.get("context_session_ids"),
                    )
                    if draft.get("context"):
                        c_payload["context"] = draft["context"]
                    if draft.get("sources") and not c_payload.get("context_sources"):
                        c_payload["context_sources"] = draft["sources"]
                c_obj = _council.start_council(
                    c_payload,
                    _invoke_alpha_turn,
                    background=True,
                    on_complete=_post_council_completion_summary,
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(201, {"ok": True, "council": c_obj, "id": c_obj["id"]})
            return
        if path == "/api/den-lead/launch" and len(parts) == 3:
            if DEMO_MODE:
                self._json(403, {"error": "read-only in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["kind"] != "human":
                self._json(403, {
                    "error": "Launching the Den Lead seat is restricted to Human/CEO",
                    "code": "human_approval_required",
                })
                return
            dl = _projects.load_den_lead()
            req_handle = str(payload.get("alpha_handle") or dl.get("alpha_handle") or "").strip().lstrip("@").lower()
            if not req_handle:
                self._json(400, {"error": "Den Lead has no alpha_handle configured"})
                return
            alpha_obj = _council.find_alpha(req_handle)
            if alpha_obj is None:
                self._json(404, {"error": "alpha persona not found: %s" % req_handle})
                return
            if not bool(payload.get("force_new")):
                cur_handle = str(dl.get("alpha_handle") or "").strip().lower()
                if not payload.get("alpha_handle") or req_handle == cur_handle:
                    live_seat, _seat_st = _find_live_den_lead_seat(dl)
                    if live_seat is not None:
                        self._json(200, {
                            "ok": True,
                            "reused": True,
                            "id": live_seat["id"],
                            "thread_id": live_seat["id"],
                            "den_lead": _enrich_den_lead(dl),
                            "alpha": alpha_obj,
                        })
                        return
            status, resp = _boot_den_lead_seat(dl, prompt_text=str(payload.get("prompt") or "").strip(), payload=payload)
            self._json(status, resp)
            return
        if path == "/api/projects" and len(parts) == 2:
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["kind"] != "human" and caller["tier"] != "den_lead":
                self._json(403, {
                    "error": "Creating projects is restricted to Human/CEO",
                    "code": "human_only",
                })
                return
            if caller["tier"] == "den_lead":
                req_stack = str(payload.get("model_stack_id") or "").strip()
                if req_stack and req_stack != _projects.DEFAULT_MODEL_STACK_ID:
                    self._json(403, {
                        "error": "Den Lead cannot assign a non-default model_stack_id directly; submit a stack proposal instead",
                        "code": "human_approval_required",
                    })
                    return
            try:
                proj, st_proj = _projects.create_project(payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(201, {
                "ok": True,
                "project": proj,
                "projects": _projects.enrich_projects(st_proj, _list_sessions()),
                "thread_projects": st_proj["thread_projects"],
            })
            return
        if path == "/api/projects/merge" and len(parts) == 3:
            if DEMO_MODE:
                self._json(403, {"error": "read-only in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["kind"] != "human":
                code_merge = "human_approval_required" if caller["tier"] == "den_lead" else "human_only"
                self._json(403, {
                    "error": "Merging projects is restricted to Human/CEO",
                    "code": code_merge,
                })
                return
            try:
                res_merge = _projects.merge_projects(
                    payload.get("target_project_id"),
                    payload.get("source_project_ids"),
                    pack_assignments=payload.get("pack_assignments"),
                    dry_run=bool(payload.get("dry_run", False)),
                    pack_policy_mode=payload.get("pack_policy_mode"),
                )
            except LookupError as exc:
                self._json(404, {"error": str(exc)})
                return
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            if not res_merge.get("dry_run"):
                res_merge["projects"] = _projects.enrich_projects(
                    {"projects": res_merge["projects"], "thread_projects": res_merge["thread_projects"]},
                    _list_sessions(),
                )
            self._json(200, res_merge)
            return
        if path == "/api/projects/assign":
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["kind"] != "human":
                self._json(403, {
                    "error": "Reassigning thread project membership is restricted to Human/CEO",
                    "code": "human_only",
                })
                return
            tid = str(payload.get("thread_id") or "").strip()
            pid = str(payload.get("project_id") or "").strip()
            try:
                st_proj = _projects.assign_thread_project(tid, pid, pack_id=payload.get("pack_id"))
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except LookupError:
                self._json(404, {"error": "project not found"})
                return
            self._json(200, {
                "ok": True,
                "projects": _projects.enrich_projects(st_proj, _list_sessions()),
                "thread_projects": st_proj["thread_projects"],
            })
            return
        if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "packs":
            if DEMO_MODE:
                self._json(403, {"error": "read-only in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["kind"] != "human":
                code_pack_new = "human_approval_required" if caller["tier"] == "den_lead" else "human_only"
                self._json(403, {
                    "error": "Creating project packs is restricted to Human/CEO",
                    "code": code_pack_new,
                })
                return
            try:
                pack_new, proj_new, st_proj_new = _projects.add_project_pack(urllib.parse.unquote(parts[2]), payload)
            except LookupError as exc:
                self._json(404, {"error": str(exc)})
                return
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(201, {
                "ok": True,
                "pack": pack_new,
                "project": proj_new,
                "projects": _projects.enrich_projects(st_proj_new, _list_sessions()),
                "thread_projects": st_proj_new["thread_projects"],
            })
            return
        if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "failover":
            if DEMO_MODE:
                self._json(403, {"error": "read-only in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["kind"] != "human" and caller["tier"] != "den_lead":
                self._json(403, {
                    "error": "Project failover is restricted to Human/CEO or the Den Lead",
                    "code": "human_only",
                })
                return
            fo_proj = _projects.get_project(urllib.parse.unquote(parts[2]))
            if (
                caller["tier"] == "den_lead"
                and fo_proj is not None
                and str(((fo_proj.get("permission_delegation") or {}).get("mode") or "").strip().lower()) == "human_only"
            ):
                self._json(403, {
                    "error": "Project '%s' is configured as human_only; failover requires Human/CEO approval" % (
                        fo_proj.get("name") or fo_proj.get("id") or ""
                    ),
                    "code": "human_approval_required",
                })
                return
            target_pack_ref = str(
                payload.get("target_pack_id") or payload.get("pack_id") or payload.get("target_pack_slug") or ""
            ).strip()
            if not target_pack_ref:
                self._json(400, {"error": "target_pack_id is required"})
                return
            try:
                evt, proj_fo, st_proj_fo = _projects.failover_project_pack(
                    urllib.parse.unquote(parts[2]),
                    target_pack_ref,
                    reason=str(payload.get("reason") or ""),
                    drain_current_state=str(payload.get("drain_current_state") or "draining"),
                    actor=str(caller.get("alpha_handle") or caller.get("tier") or "human"),
                )
            except LookupError as exc:
                self._json(404, {"error": str(exc)})
                return
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            notified = False
            if bool(payload.get("notify_lead", False)):
                live_seat_fo = _find_live_project_lead_seat(proj_fo, pack_id=evt.get("to_pack_id"))
                if live_seat_fo:
                    notified, _fo_deliver_err = _deliver_bridge_message_to_thread(
                        live_seat_fo["id"],
                        "[Pack Failover] Project %s failed over to pack %s. Reason: %s" % (
                            proj_fo.get("name") or "",
                            evt.get("to_pack_slug") or evt.get("to_pack_id") or "",
                            evt.get("reason") or "manual failover",
                        ),
                        is_bridge_reply=False,
                    )
            self._json(200, {
                "ok": True,
                "event": evt,
                "notified": notified,
                "project": proj_fo,
                "projects": _projects.enrich_projects(st_proj_fo, _list_sessions()),
                "thread_projects": st_proj_fo["thread_projects"],
            })
            return
        if len(parts) == 4 and parts[:2] == ["api", "projects"] and parts[3] == "stack-proposal":
            if DEMO_MODE:
                self._json(403, {"error": "read-only in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["tier"] in ("beta", "pup"):
                self._json(403, {
                    "error": "Only Project Alphas or Human callers may propose model stack changes",
                    "code": "alpha_only",
                })
                return
            target_pid = urllib.parse.unquote(parts[2])
            prop_payload = dict(payload)
            if caller["tier"] == "alpha":
                if caller["project_id"] and caller["project_id"] != target_pid:
                    self._json(403, {
                        "error": "cross_project_denied: Alpha cannot propose stack changes for another project",
                        "code": "cross_project_denied",
                    })
                    return
                if caller.get("thread_id"):
                    prop_payload["proposed_by_thread_id"] = caller["thread_id"]
                if caller.get("alpha_handle"):
                    prop_payload["proposed_by_alpha"] = caller["alpha_handle"]
            elif caller["tier"] == "den_lead":
                if caller.get("thread_id"):
                    prop_payload["proposed_by_thread_id"] = caller["thread_id"]
                if caller.get("alpha_handle"):
                    prop_payload["proposed_by_alpha"] = caller["alpha_handle"]
            proposed_stack_id = str(prop_payload.get("proposed_stack_id") or "").strip()
            if proposed_stack_id:
                profiles = _providers.load_profiles_state().get("profiles") or []
                known_ids = {str(p.get("id") or "") for p in profiles if isinstance(p, dict)}
                if known_ids and proposed_stack_id not in known_ids:
                    self._json(400, {"error": "unknown model stack: %s" % proposed_stack_id})
                    return
            try:
                proj, st_proj = _projects.propose_model_stack(target_pid, prop_payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except LookupError:
                self._json(404, {"error": "project not found"})
                return
            self._json(201, {
                "ok": True,
                "project": proj,
                "proposal": proj["pending_stack_proposal"],
                "projects": _projects.enrich_projects(st_proj, _list_sessions()),
            })
            return
        if len(parts) == 5 and parts[:2] == ["api", "projects"] and parts[3:] == ["fence-events", "ack"]:
            if DEMO_MODE:
                self._json(403, {"error": "read-only in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["tier"] in ("beta", "pup"):
                self._json(403, {
                    "error": "Only Project Alphas or Human callers may acknowledge fence warnings",
                    "code": "alpha_only",
                })
                return
            pid = urllib.parse.unquote(parts[2])
            if caller["tier"] == "alpha" and caller["project_id"] and caller["project_id"] != pid:
                self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                return
            try:
                res = _projects.ack_fence_events(pid, event_ids=payload.get("event_ids"))
            except LookupError:
                self._json(404, {"error": "project not found"})
                return
            self._json(200, res)
            return
        if len(parts) == 5 and parts[:2] == ["api", "projects"] and parts[3:] == ["permissions", "rules"]:
            if DEMO_MODE:
                self._json(403, {"error": "read-only in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            pid = urllib.parse.unquote(parts[2])
            proj = _projects.get_project(pid)
            if proj is None:
                self._json(404, {"error": "project not found"})
                return
            ok_auth, err_code, err_msg = _permissions.can_agent_approve_project_request(
                proj, caller, {"permission_tier": 2, "human_only": False}, action="allow_for_project"
            )
            if not ok_auth:
                self._json(403, {"error": err_msg, "code": err_code})
                return
            try:
                res = _permissions.add_project_permission_rule(
                    pid,
                    payload.get("rule"),
                    actor_thread_id=caller.get("thread_id") or "",
                    actor_tier=caller.get("tier") or "human",
                    actor_handle=caller.get("alpha_handle") or "",
                    reason=str(payload.get("reason") or ""),
                    projects_dir=_projects._resolve_projects_dir(),
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(201, res)
            return
        if len(parts) == 5 and parts[:2] == ["api", "projects"] and parts[3:] == ["stack-proposal", "resolve"]:
            if DEMO_MODE:
                self._json(403, {"error": "read-only in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["kind"] != "human":
                err_code = "human_approval_required" if caller["tier"] == "den_lead" else "human_only"
                self._json(403, {
                    "error": "Resolving model stack proposals is restricted to Human/CEO",
                    "code": err_code,
                })
                return
            try:
                proj, resolved_prop, st_proj = _projects.resolve_model_stack_proposal(
                    urllib.parse.unquote(parts[2]), payload.get("decision"), note=str(payload.get("note") or "")
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except LookupError:
                self._json(404, {"error": "project not found"})
                return
            self._json(200, {
                "ok": True,
                "decision": resolved_prop["status"],
                "project": proj,
                "proposal": resolved_prop,
                "projects": _projects.enrich_projects(st_proj, _list_sessions()),
            })
            return
        if len(parts) == 5 and parts[:2] == ["api", "projects"] and parts[3:] == ["seat", "launch"]:
            if DEMO_MODE:
                self._json(403, {"error": "read-only in demo mode"})
                return
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["tier"] in ("beta", "pup"):
                self._json(403, {
                    "error": "Only Project Alphas or Human/CEO may launch a Lead Alpha seat",
                    "code": "alpha_only",
                })
                return
            seat_pid = urllib.parse.unquote(parts[2])
            if caller["tier"] == "alpha" and caller.get("project_id") and caller["project_id"] != seat_pid:
                self._json(403, {
                    "error": "cross_project_denied: Alpha can only launch its own project's Lead Alpha seat",
                    "code": "cross_project_denied",
                })
                return
            self._post_project_seat_launch(seat_pid, payload)
            return
        if len(parts) == 5 and parts[:2] == ["api", "projects"] and parts[3:] == ["bridge", "inbox"]:
            self._post_project_bridge_inbox(parts[2], payload)
            return
        if len(parts) == 5 and parts[:2] == ["api", "projects"] and parts[3:] == ["bridge", "dispatch"]:
            self._post_project_bridge_dispatch(parts[2], payload)
            return
        if len(parts) == 6 and parts[:2] == ["api", "projects"] and parts[3] == "bridge" and parts[5] == "reply":
            self._post_project_bridge_reply(parts[2], parts[4], payload)
            return
        if len(parts) == 6 and parts[:2] == ["api", "projects"] and parts[4:] == ["bridge", "inbox"]:
            self._post_project_bridge_inbox(
                "%s/%s" % (urllib.parse.unquote(parts[2]), urllib.parse.unquote(parts[3])),
                payload,
            )
            return
        if len(parts) == 6 and parts[:2] == ["api", "projects"] and parts[4:] == ["bridge", "dispatch"]:
            self._post_project_bridge_dispatch(
                "%s/%s" % (urllib.parse.unquote(parts[2]), urllib.parse.unquote(parts[3])),
                payload,
            )
            return
        if len(parts) == 7 and parts[:2] == ["api", "projects"] and parts[4] == "bridge" and parts[6] == "reply":
            self._post_project_bridge_reply(
                "%s/%s" % (urllib.parse.unquote(parts[2]), urllib.parse.unquote(parts[3])),
                parts[5],
                payload,
            )
            return
        if len(parts) == 4 and parts[:2] == ["api", "councils"] and parts[3] == "message":
            try:
                c_obj = _council.inject_human_turn(
                    parts[2],
                    payload.get("message"),
                    _invoke_alpha_turn,
                    background=True,
                    on_complete=_post_council_completion_summary,
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except LookupError:
                self._json(404, {"error": "council not found"})
                return
            self._json(202, {"ok": True, "council": c_obj})
            return
        if len(parts) == 4 and parts[:2] == ["api", "councils"] and parts[3] == "stop":
            try:
                c_obj = _council.stop_council(parts[2])
            except LookupError:
                self._json(404, {"error": "council not found"})
                return
            self._json(200, {"ok": True, "council": c_obj})
            return
        if len(parts) == 4 and parts[:2] == ["api", "councils"] and parts[3] == "archive":
            archived_val = payload.get("archived")
            if not isinstance(archived_val, bool):
                self._json(400, {"error": "archived must be a boolean"})
                return
            try:
                c_obj = _council.set_council_archived(parts[2], archived_val)
            except LookupError:
                self._json(404, {"error": "council not found"})
                return
            self._json(200, {"ok": True, "council": c_obj, "councils": _council.list_councils()})
            return
        if len(parts) == 4 and parts[:2] == ["api", "councils"] and parts[3] == "project":
            proj_id = str(payload.get("project_id") or "").strip()
            if proj_id:
                st_proj = _projects.load_projects_state()
                if not any(p.get("id") == proj_id for p in (st_proj.get("projects") or [])):
                    self._json(404, {"error": "project not found"})
                    return
            try:
                c_obj = _council.set_council_project(parts[2], proj_id)
            except LookupError:
                self._json(404, {"error": "council not found"})
                return
            self._json(200, {"ok": True, "council": c_obj, "councils": _council.list_councils()})
            return
        if path == "/api/council/ask":
            caller = self._require_valid_caller()
            if caller is None:
                return
            if caller["tier"] == "pup":
                self._json(403, {
                    "error": "Pups cannot invoke council consults",
                    "code": "pup_council_consult_denied",
                })
                return
            from_h = str(payload.get("from_handle") or "wolfe").strip()
            to_h = str(payload.get("to_handle") or "").strip()
            question = payload.get("question") or payload.get("message") or ""
            ask_cwd = str(payload.get("cwd") or _get_default_cwd()).strip()
            rounds = payload.get("max_rounds", 1)
            ask_pid = str(payload.get("project_id") or "").strip()
            if caller["tier"] == "beta":
                c_pid = caller.get("project_id") or ""
                c_proj = _projects.get_project(c_pid) if c_pid else None
                beta_ok = bool((c_proj.get("bridge_policy") or {}).get("allow_beta_council_consults", False)) if c_proj else False
                if not beta_ok:
                    self._json(403, {
                        "error": "Beta council consults are disabled for this project; escalate to your Project's Lead Alpha.",
                        "code": "beta_council_consult_disabled",
                    })
                    return
                if ask_pid and ask_pid != c_pid:
                    self._json(403, {
                        "error": "cross_project_denied: Beta council consults must stay within your project",
                        "code": "cross_project_denied",
                    })
                    return
                ask_pid = c_pid
                if "cwd" in payload and str(payload.get("cwd") or "").strip():
                    if not _permissions.evaluate_project_path_fence(c_proj, payload["cwd"], is_write=True)["allowed"]:
                        self._json(403, {
                            "error": "cwd is outside project fence",
                            "code": "outside_project_fence",
                        })
                        return
                elif c_proj.get("root_cwd"):
                    ask_cwd = c_proj["root_cwd"]
            ask_ctx = payload.get("context")
            ask_sources = payload.get("context_sources")
            if ask_ctx is None and payload.get("auto_context", True) is not False and not DEMO_MODE:
                draft = _draft_council_context(
                    cwd=ask_cwd,
                    project_id=ask_pid,
                    session_ids=payload.get("context_session_ids"),
                )
                ask_ctx = draft.get("context") or ""
                if not ask_sources:
                    ask_sources = draft.get("sources") or []
            raw_ask_origin = str(payload.get("origin_thread_id") or caller.get("thread_id") or "").strip()
            ask_origin = _validate_thread_id(raw_ask_origin) if raw_ask_origin else ""
            if not to_h:
                self._json(400, {"error": "to_handle is required"})
                return
            try:
                res = _council.consult_alpha(
                    from_h, to_h, question, ask_cwd, _invoke_alpha_turn,
                    background=True, max_rounds=rounds,
                    context=ask_ctx or "", context_sources=ask_sources, project_id=ask_pid,
                    origin_thread_id=ask_origin or "",
                    on_complete=_post_council_completion_summary,
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(201, {"ok": True, **res})
            return
        if path == "/api/config":
            self._post_config(payload)
            return
        if path == "/api/routing/preflight":
            req_m = str(payload.get("model") or "deepseek").strip()
            cfg = _read_wolfeden_config()
            pol = _providers.sanitize_routing_policy(cfg.get("routing_policy"))
            preflight = _providers.resolve_execution_route(req_m, routing_policy=pol)
            self._json(200, {"ok": True, "preflight": preflight, "routing_policy": pol})
            return
        if path == "/api/pack/notify":
            self._post_notify_pack(payload)
            return
        if path == "/api/spend-guard/refresh":
            _invalidate_spend_guard_cache()
            self._json(200, {"ok": True, "spend_guard": _compute_spend_guard(force=True)})
            return
        if path == "/api/spend-guard/claude-quota":
            try:
                snap = _save_claude_quota_snapshot(payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, {"ok": True, "snapshot": snap, "spend_guard": _compute_spend_guard(force=True)})
            return
        if len(parts) == 5 and parts[:2] == ["api", "sessions"] and parts[3] == "handoff" and parts[4] == "draft":
            try:
                source, key = _decode_session_id(parts[2])
                draft = _draft_handoff_brief(source, key)
            except ValueError:
                self._json(400, {"error": "invalid session id"})
                return
            except LookupError:
                self._json(404, {"error": "session not found"})
                return
            self._json(200, draft)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "handoff":
            try:
                source, key = _decode_session_id(parts[2])
                res = _execute_handoff(source, key, payload)
            except LookupError:
                self._json(404, {"error": "session not found"})
                return
            except (ValueError, RuntimeError) as exc:
                self._json(400, {"error": str(exc)})
                return
            except OSError as exc:
                self._json(500, {"error": "could not start handoff thread: %s" % exc})
                return
            self._json(202, res)
            return
        if path == "/api/preview" and len(parts) == 2:
            self._post_preview(payload)
            return
        if path == "/api/sessions/archive" and len(parts) == 3:
            self._post_sessions_archive_batch(payload)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "archive":
            self._post_session_archive(parts[2], payload)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "parent":
            self._post_session_parent(parts[2], payload)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "pin":
            self._post_session_pin(parts[2], payload)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "preview":
            self._post_session_preview(parts[2], payload)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "reply":
            self._post_reply(parts[2], payload)
            return
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "pr":
            if DEMO_MODE:
                self._json(403, {"error": "PR bindings cannot be modified in demo mode"})
                return
            tid = _validate_thread_id(urllib.parse.unquote(parts[2]))
            if not tid:
                self._json(400, {"error": "invalid session id"})
                return
            if not self._authorize_pr_route(tid, mutate=True):
                return
            try:
                binding = _get_pr_monitor().bind(tid, payload)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except OSError as exc:
                self._json(500, {"error": "could not save PR binding: %s" % exc})
                return
            self._json(200, {"ok": True, "bound": True, "thread_id": tid, "binding": binding})
            return
        # -- Track 2: Beads mutations (thin HTTP layer over beads_store) ----------
        if path == "/api/beads" and len(parts) == 2:
            pid = payload.get("project_id") or query.get("project_id", [""])[0]
            ctx = self._resolve_beads_context(
                pid,
                mutate=True,
                untrusted_cwd=payload.get("project_cwd") or payload.get("cwd"),
            )
            if ctx is None:
                return
            client = _beads_store.BeadsClient(allowed_roots=ctx["allowed_roots"])
            try:
                res = client.create_bead(
                    ctx["project_cwd"], payload.get("title"),
                    description=payload.get("description"), priority=payload.get("priority"),
                    labels=payload.get("labels"), deps=payload.get("deps"),
                    issue_type=payload.get("issue_type") or payload.get("type"),
                    assignee=payload.get("assignee"),
                    parent=payload.get("parent") or payload.get("parent_id") or payload.get("epic_id"),
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            if res.get("ok") and payload.get("pack_id"):
                created_id = (res.get("bead") or {}).get("id")
                if created_id:
                    store = _beads_store.TaskLinkStore(ctx["project_id"], state_dir=_projects._resolve_projects_dir())
                    try:
                        store.set_pack(created_id, payload.get("pack_id"))
                    except ValueError as exc:
                        self._json(400, {"error": str(exc)})
                        return
            self._send_beads_result(res, success_status=201, extra={"project_id": ctx["project_id"]})
            return
        if len(parts) == 4 and parts[:2] == ["api", "beads"] and parts[3] == "close":
            bead_id = urllib.parse.unquote(parts[2])
            pid = payload.get("project_id") or query.get("project_id", [""])[0]
            ctx = self._resolve_beads_context(
                pid,
                mutate=True,
                untrusted_cwd=payload.get("project_cwd") or payload.get("cwd"),
            )
            if ctx is None:
                return
            force = True
            force_raw = payload.get("force")
            if force_raw is not None:
                if not isinstance(force_raw, bool):
                    self._json(400, {"error": "force must be a boolean"})
                    return
                force = force_raw
            client = _beads_store.BeadsClient(allowed_roots=ctx["allowed_roots"])
            try:
                res = client.close_bead(ctx["project_cwd"], bead_id, reason=payload.get("reason"), force=force)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            if res.get("ok"):
                try:
                    store = _beads_store.TaskLinkStore(
                        ctx["project_id"], state_dir=_projects._resolve_projects_dir()
                    )
                    store.clear_active_beta(bead_id)
                except (OSError, ValueError):
                    pass
            self._send_beads_result(res, extra={"project_id": ctx["project_id"]})
            return
        if len(parts) == 4 and parts[:2] == ["api", "beads"] and parts[3] == "claim":
            bead_id = urllib.parse.unquote(parts[2])
            pid = payload.get("project_id") or query.get("project_id", [""])[0]
            ctx = self._resolve_beads_context(
                pid,
                mutate=True,
                untrusted_cwd=payload.get("project_cwd") or payload.get("cwd"),
            )
            if ctx is None:
                return
            force = False
            force_raw = payload.get("force")
            if force_raw is not None:
                if not isinstance(force_raw, bool):
                    self._json(400, {"error": "force must be a boolean"})
                    return
                force = force_raw
            client = _beads_store.BeadsClient(allowed_roots=ctx["allowed_roots"])
            caller = ctx["caller"]
            try:
                get_res = client.get_bead(ctx["project_cwd"], bead_id)
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            if not get_res.get("ok"):
                self._send_beads_result(get_res, extra={"project_id": ctx["project_id"]})
                return
            cur_bead = get_res.get("bead") or {}
            thread_id = payload.get("thread_id") or caller.get("thread_id") or None
            assignee = payload.get("assignee") or caller.get("alpha_handle") or None
            pack_id = (
                payload.get("pack_id")
                or ((ctx["project"].get("thread_packs") or {}).get(thread_id) if thread_id else None)
                or ctx["project"].get("primary_pack_id")
            )
            store = _beads_store.TaskLinkStore(ctx["project_id"], state_dir=_projects._resolve_projects_dir())
            prev_link = store.get_link(bead_id)
            try:
                link = store.claim_bead(
                    bead_id,
                    pack_id=pack_id,
                    assignee=assignee,
                    thread_id=thread_id,
                    role=payload.get("role") or caller.get("tier"),
                    set_active_beta=payload.get("set_active_beta"),
                    force=force,
                    current_bead_status=cur_bead.get("status"),
                    current_bead_assignee=cur_bead.get("assignee"),
                )
            except _beads_store.BeadClaimConflictError as exc:
                self._json(409, {
                    "ok": False,
                    "code": "already_claimed",
                    "error": str(exc),
                    "project_id": ctx["project_id"],
                    "bead_id": bead_id,
                    "claimed_by": exc.claimed_by,
                })
                return
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            try:
                upd_res = client.update_bead(ctx["project_cwd"], bead_id, status="in_progress", assignee=assignee)
            except ValueError as exc:
                # Roll the claim back: the bd side never changed.
                store.restore_link(bead_id, prev_link)
                self._json(400, {"error": str(exc)})
                return
            except Exception:
                store.restore_link(bead_id, prev_link)
                raise
            if not upd_res.get("ok"):
                store.restore_link(bead_id, prev_link)
                self._send_beads_result(upd_res, extra={"project_id": ctx["project_id"]})
                return
            self._json(200, {
                "ok": True,
                "project_id": ctx["project_id"],
                "bead_id": bead_id,
                "pack_id": link.get("pack_id"),
                "assignee": assignee,
                "thread_id": thread_id,
                "link": link,
                "bead": upd_res.get("bead"),
            })
            return
        if len(parts) == 4 and parts[:2] == ["api", "beads"] and parts[3] == "deps":
            bead_id = urllib.parse.unquote(parts[2])
            pid = payload.get("project_id") or query.get("project_id", [""])[0]
            ctx = self._resolve_beads_context(
                pid,
                mutate=True,
                untrusted_cwd=payload.get("project_cwd") or payload.get("cwd"),
            )
            if ctx is None:
                return
            client = _beads_store.BeadsClient(allowed_roots=ctx["allowed_roots"])
            try:
                res = client.add_dep(
                    ctx["project_cwd"], bead_id, payload.get("depends_on_id"),
                    dep_type=payload.get("dep_type") or payload.get("type"),
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._send_beads_result(res, extra={"project_id": ctx["project_id"]})
            return
        if len(parts) == 4 and parts[:2] == ["api", "beads"] and parts[3] == "links":
            bead_id = urllib.parse.unquote(parts[2])
            pid = payload.get("project_id") or query.get("project_id", [""])[0]
            ctx = self._resolve_beads_context(
                pid,
                mutate=True,
                untrusted_cwd=payload.get("project_cwd") or payload.get("cwd"),
            )
            if ctx is None:
                return
            pr_keys = ("pr_number", "pr_url", "branch", "pr_repo", "ci_status")
            has_pr = any(key in payload for key in pr_keys)
            if payload.get("thread_id") is None and not has_pr and "pack_id" not in payload:
                self._json(400, {"error": "thread_id or PR link fields required"})
                return
            store = _beads_store.TaskLinkStore(ctx["project_id"], state_dir=_projects._resolve_projects_dir())
            link = None
            try:
                if payload.get("thread_id") is not None:
                    link = store.link_thread(
                        bead_id, payload.get("thread_id"),
                        role=payload.get("role"), set_active_beta=payload.get("set_active_beta"),
                        pack_id=payload.get("pack_id"),
                    )
                elif "pack_id" in payload:
                    link = store.set_pack(bead_id, payload.get("pack_id"))
                if has_pr:
                    link = store.link_pr(
                        bead_id,
                        pr_number=payload.get("pr_number"), pr_url=payload.get("pr_url"),
                        branch=payload.get("branch"), pr_repo=payload.get("pr_repo"),
                        ci_status=payload.get("ci_status"),
                    )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            self._json(200, {"ok": True, "project_id": ctx["project_id"], "bead_id": bead_id, "link": link})
            return
        if path == "/api/runs/launch":
            self._post_launch(payload)
            return
        self._json(404, {"error": "not found"})

    def _authorize_pr_route(self, tid, *, mutate=False):
        """Enforce caller/project isolation on /api/sessions/<id>/pr routes."""
        caller = self._require_valid_caller()
        if caller is None:
            return False
        if caller["kind"] == "human":
            return True
        tier = str(caller.get("tier") or "").strip().lower()
        caller_tid = str(caller.get("thread_id") or "").strip()
        if tier == "pup":
            if mutate:
                self._json(403, {"error": "Pups cannot bind or unbind PR monitors", "code": "pup_forbidden"})
                return False
            if tid != caller_tid:
                self._json(403, {"error": "Pups can only inspect their own PR binding", "code": "cross_thread_denied"})
                return False
            return True
        if tid == caller_tid:
            return True
        caller_pid = str(caller.get("project_id") or "").strip()
        if not caller_pid and tier == "beta":
            self._json(403, {"error": "cross_thread_denied", "code": "cross_thread_denied"})
            return False
        if caller_pid:
            tp = (_projects.load_projects_state() or {}).get("thread_projects") or {}
            target_pid = _resolve_session_project_id(tid, thread_projects=tp)
            if target_pid != caller_pid:
                self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                return False
        return True

    # -- Track 2 helpers: Beads routes + Health Cockpit ---------------------------

    def _resolve_beads_context(self, project_id_raw, *, mutate=False, allow_empty_project=False, untrusted_cwd=None):
        """Resolve caller + project fence for /api/beads/* and /api/cockpit/health.

        Returns ``{"caller", "project", "project_id", "project_cwd", "allowed_roots"}``
        or ``None`` when a refusal has already been sent to the client. The beads
        working directory always comes from the project manifest (``root_cwd`` /
        ``cwd``); a request-supplied ``project_cwd``/``cwd`` is validated against
        the fence but never executed.
        """
        caller = self._require_valid_caller()
        if caller is None:
            return None
        if mutate:
            if DEMO_MODE:
                self._json(403, {"error": "Beads cannot be modified in demo mode", "code": "demo_mode"})
                return None
            if caller["kind"] != "human":
                tier_mut = str(caller.get("tier") or "").strip().lower()
                if tier_mut == "pup":
                    self._json(403, {"error": "Pups have read-only access to Beads", "code": "pup_forbidden"})
                    return None
                if tier_mut == "den_lead":
                    self._json(403, {"error": "Den Lead has read-only access to project Beads", "code": "den_lead_read_only"})
                    return None
        tier = str(caller.get("tier") or "").strip().lower()
        caller_pid = str(caller.get("project_id") or "").strip()
        req_pid = str(project_id_raw or "").strip()
        if caller["kind"] != "human" and tier != "den_lead":
            # Project-scoped agent: the token's project is the only fence it gets.
            # Den Lead keeps read-all visibility and is checked separately above.
            if not caller_pid:
                self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                return None
            if req_pid and req_pid != caller_pid:
                self._json(403, {"error": "cross_project_denied", "code": "cross_project_denied"})
                return None
            project_id = caller_pid
        else:
            project_id = req_pid
        if not project_id:
            if allow_empty_project:
                return {"caller": caller, "project": None, "project_id": "", "project_cwd": None, "allowed_roots": []}
            self._json(400, {"error": "project_id is required", "code": "missing_project_id"})
            return None
        try:
            project_id = _beads_store.validate_project_id(project_id)
        except ValueError as exc:
            self._json(400, {"error": str(exc), "code": "invalid_project_id"})
            return None
        proj = _projects.get_project(project_id)
        if proj is None:
            self._json(404, {"error": "project not found", "code": "project_not_found"})
            return None
        project_cwd = str(proj.get("root_cwd") or proj.get("cwd") or "").strip()
        allowed_roots: list[str] = []
        if project_cwd:
            allowed_roots.append(project_cwd)
        for entry in (proj.get("extra_dirs") or []):
            if isinstance(entry, dict):
                text = str(entry.get("path") or entry.get("dir") or "").strip()
            else:
                text = str(entry or "").strip()
            if text:
                allowed_roots.append(text)
        if untrusted_cwd is not None and str(untrusted_cwd).strip():
            try:
                _beads_store.validate_project_cwd(untrusted_cwd, allowed_roots=allowed_roots)
            except ValueError:
                self._json(403, {"error": "cwd outside project fence", "code": "cross_project_denied"})
                return None
        if project_cwd:
            try:
                project_cwd = str(_beads_store.validate_project_cwd(project_cwd, allowed_roots=allowed_roots))
            except ValueError as exc:
                if allow_empty_project:
                    # Cockpit degrades gracefully: no cwd -> the DAG reports the error.
                    project_cwd = None
                else:
                    self._json(400, {"error": str(exc), "code": "invalid_project_cwd"})
                    return None
        elif not allow_empty_project:
            self._json(400, {"error": "project has no usable root_cwd", "code": "invalid_project_cwd"})
            return None
        return {
            "caller": caller,
            "project": proj,
            "project_id": project_id,
            "project_cwd": project_cwd,
            "allowed_roots": allowed_roots,
        }

    def _send_beads_result(self, res, *, success_status=200, extra=None):
        """Map a BeadsClient/TaskLinkStore result dict onto an HTTP response."""
        if res.get("ok"):
            out = dict(res)
            if extra:
                out.update(extra)
            self._json(success_status, out)
            return
        code = str(res.get("code") or "")
        status = {
            "bd_not_found": 503,
            "bd_timeout": 504,
            "not_found": 404,
            "bd_error": 502,
            "invalid_json": 502,
        }.get(code, 400)
        self._json(status, res)

    def _enrich_beads(self, beads, project_id):
        """Attach the WolfeDen thread/PR linkage block to bd bead rows."""
        if not project_id:
            return beads
        store = _beads_store.TaskLinkStore(project_id, state_dir=_projects._resolve_projects_dir())
        try:
            sessions = _list_sessions()
        except Exception:
            sessions = []
        try:
            pr_states = _get_pr_monitor().list_bindings()
        except Exception:
            pr_states = []
        return store.enrich_beads(beads, sessions=sessions, pr_states=pr_states)

    def _post_session_archive(self, encoded, payload):
        if DEMO_MODE:
            self._json(403, {"error": "Thread archive state cannot be modified in demo mode"})
            return
        caller = self._require_valid_caller()
        if caller is None:
            return
        tid = _validate_thread_id(urllib.parse.unquote(encoded))
        if not tid:
            self._json(400, {"error": "invalid session id"})
            return
        if caller["kind"] == "agent":
            allowed, st_a, body_a = _session_ops.check_session_access(
                caller, {"id": tid}, action="mutate", srv=sys.modules[__name__]
            )
            if not allowed:
                self._json(st_a, body_a)
                return
        archived = payload.get("archived")
        if not isinstance(archived, bool):
            self._json(400, {"error": "archived must be a boolean"})
            return
        if "cascade" in payload and payload.get("cascade") is not None:
            if not isinstance(payload.get("cascade"), bool):
                self._json(400, {"error": "cascade must be a boolean"})
                return
            cascade = payload.get("cascade")
        else:
            # Archiving cascades to eligible descendants by default; unarchiving never does.
            cascade = bool(archived)
        alias_ids = payload.get("alias_ids")
        if alias_ids is not None and (not isinstance(alias_ids, list) or not all(isinstance(x, str) for x in alias_ids)):
            self._json(400, {"error": "alias_ids must be a list of strings"})
            return
        if caller["kind"] == "agent" and alias_ids:
            # Agents may only alias threads they could mutate themselves: an alias
            # must not smuggle a sibling's id (Pups) or another project's id past the fence.
            for raw_aid in alias_ids:
                aid = _validate_thread_id(raw_aid)
                if not aid:
                    self._json(400, {"error": "invalid alias_id"})
                    return
                allowed_a, st_a, body_a = _session_ops.check_session_access(
                    caller, {"id": aid}, action="mutate", srv=sys.modules[__name__]
                )
                if not allowed_a:
                    self._json(st_a, body_a)
                    return
        try:
            res = _set_thread_archived(tid, archived, alias_ids=alias_ids, cascade=cascade, caller=caller)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._json(500, {"error": "could not update archive state: %s" % exc})
            return
        self._json(200, {"ok": True, **res})

    def _post_sessions_archive_batch(self, payload):
        if DEMO_MODE:
            self._json(403, {"error": "Thread archive state cannot be modified in demo mode"})
            return
        caller = self._require_valid_caller()
        if caller is None:
            return
        ids = payload.get("ids")
        archived = payload.get("archived", True)
        if not isinstance(ids, list) or not ids or not all(isinstance(x, str) for x in ids):
            self._json(400, {"error": "ids must be a non-empty list of strings"})
            return
        if not isinstance(archived, bool):
            self._json(400, {"error": "archived must be a boolean"})
            return
        if caller["kind"] == "agent":
            # The batch route bypassed per-session fencing entirely: an agent could
            # archive (or unarchive) any sibling's or any other project's session.
            for raw_id in ids:
                tid_b = _validate_thread_id(raw_id)
                if not tid_b:
                    self._json(400, {"error": "invalid session id"})
                    return
                allowed_b, st_b, body_b = _session_ops.check_session_access(
                    caller, {"id": tid_b}, action="mutate", srv=sys.modules[__name__]
                )
                if not allowed_b:
                    self._json(st_b, body_b)
                    return
        try:
            res = _set_threads_archived(ids, archived)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._json(500, {"error": "could not update archive state: %s" % exc})
            return
        self._json(200, {"ok": True, **res})

    def _post_session_pin(self, encoded, payload):
        if DEMO_MODE:
            self._json(403, {"error": "Thread pin state cannot be modified in demo mode"})
            return
        caller = self._require_valid_caller()
        if caller is None:
            return
        tid = _validate_thread_id(urllib.parse.unquote(encoded))
        if not tid:
            self._json(400, {"error": "invalid session id"})
            return
        pinned = payload.get("pinned")
        if not isinstance(pinned, bool):
            self._json(400, {"error": "pinned must be a boolean"})
            return
        alias_ids = payload.get("alias_ids")
        if alias_ids is not None and (not isinstance(alias_ids, list) or not all(isinstance(x, str) for x in alias_ids)):
            self._json(400, {"error": "alias_ids must be a list of strings"})
            return
        if caller["kind"] == "agent":
            # Pinning mutates session prefs, so it rides the same fences as archive.
            allowed_p, st_p, body_p = _session_ops.check_session_access(
                caller, {"id": tid}, action="mutate", srv=sys.modules[__name__]
            )
            if not allowed_p:
                self._json(st_p, body_p)
                return
            for raw_aid in alias_ids or ():
                aid = _validate_thread_id(raw_aid)
                if not aid:
                    self._json(400, {"error": "invalid alias_id"})
                    return
                allowed_pa, st_pa, body_pa = _session_ops.check_session_access(
                    caller, {"id": aid}, action="mutate", srv=sys.modules[__name__]
                )
                if not allowed_pa:
                    self._json(st_pa, body_pa)
                    return
        try:
            res = _set_thread_pinned(tid, pinned, alias_ids=alias_ids)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._json(500, {"error": "could not update pin state: %s" % exc})
            return
        self._json(200, {"ok": True, **res})

    def _post_session_parent(self, encoded, payload):
        if DEMO_MODE:
            self._json(403, {"error": "Thread parent cannot be modified in demo mode"})
            return
        caller = self._require_valid_caller()
        if caller is None:
            return
        # Reject unauthenticated/unauthorized/pup callers before probing meta files or payload.
        if caller["kind"] == "human":
            tier = "human"
        elif caller["kind"] == "agent":
            if not caller.get("authenticated"):
                self._json(401, {
                    "error": "Mutating session operations require an authenticated Bearer token (Authorization: Bearer $WOLFEDEN_THREAD_TOKEN)",
                    "code": "auth_token_required",
                })
                return
            tier = str(caller.get("tier") or "").strip().lower()
            if tier == "pup":
                self._json(403, {"error": "Pups cannot re-parent threads", "code": "pup_forbidden"})
                return
            if tier not in ("den_lead", "alpha", "beta"):
                self._json(403, {"error": "Only Human, Den Lead, Alpha, or Beta callers can re-parent threads", "code": "tier_forbidden"})
                return
        else:
            self._json(403, {"error": "unauthorized caller", "code": "unauthorized"})
            return
        tid = _validate_thread_id(urllib.parse.unquote(encoded))
        if not tid:
            self._json(400, {"error": "invalid session id"})
            return
        if not tid.startswith("harness:"):
            self._json(400, {"error": "Only harness threads can be re-parented"})
            return
        run_id = tid.split(":", 1)[1]
        meta_path, _ = _find_harness_files(run_id)
        if not meta_path.is_file():
            self._json(404, {"error": "session not found"})
            return
        try:
            raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._json(404, {"error": "session not found"})
            return
        if not isinstance(raw_meta, dict):
            self._json(404, {"error": "session not found"})
            return
        target_meta = _enrich_harness_entry(raw_meta, run_id)
        target_meta["id"] = tid
        if "parent_id" not in payload:
            self._json(400, {"error": "parent_id is required (string or null)"})
            return
        raw_pid = payload.get("parent_id")
        if raw_pid is None or (isinstance(raw_pid, str) and not raw_pid.strip()):
            new_pid = None
        elif isinstance(raw_pid, str):
            new_pid = _validate_thread_id(raw_pid)
            if not new_pid:
                self._json(400, {"error": "invalid parent_id"})
                return
            if new_pid == tid:
                self._json(400, {"error": "cannot parent a thread to itself"})
                return
        else:
            self._json(400, {"error": "parent_id must be a string or null"})
            return

        # Enforce project fencing on target before scanning sessions or probing parent_id.
        if caller["kind"] == "agent":
            if tier == "den_lead":
                p_id = str(_resolve_session_project_id(target_meta) or "").strip()
                if p_id:
                    proj_obj = _projects.get_project(p_id)
                    if proj_obj is not None:
                        del_mode = str(((proj_obj.get("permission_delegation") or {}).get("mode") or "beta_delegated")).strip().lower()
                        if del_mode == "human_only":
                            self._json(403, {
                                "error": "Re-parenting threads in a human_only project requires Human/CEO approval",
                                "code": "human_approval_required",
                            })
                            return
            else:
                allowed_t, st_t, body_t = _session_ops.check_session_access(
                    caller, target_meta, action="mutate", srv=sys.modules[__name__]
                )
                if not allowed_t:
                    self._json(st_t, body_t)
                    return

        new_parent_meta = None
        if new_pid is not None:
            def _index_sessions(session_rows):
                idx = {}
                for s in session_rows:
                    if not isinstance(s, dict):
                        continue
                    sid = str(s.get("id") or "").strip()
                    if sid:
                        idx[sid] = s
                    for aid in (s.get("alias_ids") or ()):
                        aid_str = str(aid or "").strip()
                        if aid_str and aid_str not in idx:
                            idx[aid_str] = s
                return idx

            sessions = _list_sessions()
            by_id = _index_sessions(sessions)
            new_parent_meta = by_id.get(new_pid)
            if new_parent_meta is None:
                # The TTL cache may predate the target thread's creation: rescan once
                # before reporting the parent missing.
                sessions = _list_sessions(use_cache=False)
                by_id = _index_sessions(sessions)
                new_parent_meta = by_id.get(new_pid)
            if new_parent_meta is None:
                self._json(404, {"error": "parent session not found"})
                return
            new_pid = str(new_parent_meta.get("id") or new_pid).strip()
            if new_pid == tid:
                self._json(400, {"error": "cannot parent a thread to itself"})
                return
            if caller["kind"] == "agent":
                tier = str(caller.get("tier") or "").strip().lower()
                if tier == "den_lead":
                    p_id = str(_resolve_session_project_id(new_parent_meta) or "").strip()
                    if p_id:
                        proj_obj = _projects.get_project(p_id)
                        if proj_obj is not None:
                            del_mode = str(((proj_obj.get("permission_delegation") or {}).get("mode") or "beta_delegated")).strip().lower()
                            if del_mode == "human_only":
                                self._json(403, {
                                    "error": "Re-parenting threads in a human_only project requires Human/CEO approval",
                                    "code": "human_approval_required",
                                })
                                return
                else:
                    allowed_p, st_p, body_p = _session_ops.check_session_access(
                        caller, new_parent_meta, action="read", srv=sys.modules[__name__]
                    )
                    if not allowed_p:
                        self._json(st_p, body_p)
                        return
            # Walk the candidate parent's ancestors: the thread must not already sit
            # above it, or the sidebar tree would gain a cycle.
            cur = new_pid
            visited_anc = set()
            while cur and cur not in visited_anc:
                if cur == tid:
                    self._json(400, {"error": "cycle detected"})
                    return
                visited_anc.add(cur)
                node = by_id.get(cur)
                if not isinstance(node, dict):
                    break
                nxt = node.get("parent_id")
                if isinstance(nxt, str) and nxt.strip():
                    nxt_node = by_id.get(nxt.strip())
                    cur = nxt_node["id"] if isinstance(nxt_node, dict) else nxt.strip()
                else:
                    cur = None

        def _apply_parent(cur):
            upd = {"parent_id": new_pid}
            if new_pid is None:
                upd["parent_session_id"] = None
                upd["parent_detached"] = True
            else:
                upd["parent_detached"] = False
                old_psid = str(cur.get("parent_session_id") or "").strip()
                if old_psid and old_psid != new_pid:
                    upd["parent_session_id"] = None
            return upd

        try:
            _update_harness_meta_atomic(meta_path, _apply_parent, run_id=run_id)
        except OSError as exc:
            self._json(500, {"error": "could not update thread parent: %s" % exc})
            return
        _SIDEBAR_SSE_HUB.publish("sessions", {"reason": "reparent", "id": tid, "parent_id": new_pid})
        self._json(200, {"ok": True, "id": tid, "parent_id": new_pid})

    def _post_session_preview(self, encoded, payload):
        if DEMO_MODE:
            self._json(403, {"error": "Previews cannot be modified in demo mode"})
            return
        tid = _validate_thread_id(urllib.parse.unquote(encoded))
        if not tid:
            self._json(400, {"error": "invalid session id"})
            return
        if "text" not in payload:
            self._json(400, {"error": "text is required"})
            return
        raw_text = payload.get("text")
        raw_kind = payload.get("kind")
        try:
            res = _set_thread_preview(tid, raw_text, kind=raw_kind)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._json(500, {"error": "could not update status preview: %s" % exc})
            return
        self._json(200, {"ok": True, **res})

    def _post_preview(self, payload):
        if DEMO_MODE:
            self._json(403, {"error": "Previews cannot be modified in demo mode"})
            return
        raw_tid = payload.get("thread_id")
        tid = _validate_thread_id(raw_tid)
        if not tid:
            self._json(400, {"error": "valid thread_id is required"})
            return
        if "text" not in payload:
            self._json(400, {"error": "text is required"})
            return
        raw_text = payload.get("text")
        raw_kind = payload.get("kind")
        try:
            res = _set_thread_preview(tid, raw_text, kind=raw_kind)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._json(500, {"error": "could not update status preview: %s" % exc})
            return
        self._json(200, {"ok": True, **res})

    def _post_config(self, payload):
        updates = {}
        turned_on = False
        if "auto_update" in payload:
            if not isinstance(payload["auto_update"], bool):
                self._json(400, {"error": "auto_update must be a boolean"})
                return
            was_on = bool(_read_wolfeden_config().get("auto_update", False))
            updates["auto_update"] = payload["auto_update"]
            turned_on = payload["auto_update"] and not was_on
        if "update_channel" in payload:
            ch = str(payload["update_channel"] or "").strip().lower()
            if ch not in ALLOWED_UPDATE_CHANNELS:
                self._json(400, {"error": "update_channel must be stable, beta, or latest"})
                return
            updates["update_channel"] = ch
        if "default_cwd" in payload:
            dc = payload["default_cwd"]
            if not isinstance(dc, str) or not dc.strip():
                self._json(400, {"error": "default_cwd must be a non-empty string"})
                return
            updates["default_cwd"] = str(pathlib.Path(dc.strip()).expanduser())
        def _stale_prefs_response(cur_cfg, cur_ver):
            self._json(409, {
                "error": "stale or missing expected_prefs_version; use /api/sessions/<id>/archive or /api/sessions/<id>/pin",
                "archived_ids": _clean_archived_ids(cur_cfg.get("archived_ids")),
                "pinned_ids": _clean_id_list(cur_cfg.get("pinned_ids")),
                "prefs_version": cur_ver,
            })

        expected_ver = payload.get("expected_prefs_version")
        has_pref_lists = "pinned_ids" in payload or "archived_ids" in payload
        if has_pref_lists:
            # A stale tab may post a whole pref list it read long ago, silently clobbering
            # newer archives/pins. Reject that before any side-effect (warm pool shutdown,
            # config write, SSE) unless the caller proves it saw the current version.
            cur_cfg = _read_wolfeden_config()
            cur_ver = _read_prefs_version(cur_cfg)
            if not isinstance(expected_ver, int) or isinstance(expected_ver, bool) or expected_ver != cur_ver:
                _stale_prefs_response(cur_cfg, cur_ver)
                return
        if "pinned_ids" in payload:
            if not isinstance(payload["pinned_ids"], list) or not all(isinstance(x, str) for x in payload["pinned_ids"]):
                self._json(400, {"error": "pinned_ids must be a list of strings"})
                return
            updates["pinned_ids"] = _clean_id_list(payload["pinned_ids"])
        if "archived_ids" in payload:
            if not isinstance(payload["archived_ids"], list) or not all(isinstance(x, str) for x in payload["archived_ids"]):
                self._json(400, {"error": "archived_ids must be a list of strings"})
                return
            updates["archived_ids"] = _clean_archived_ids(payload["archived_ids"])
        if "custom_titles" in payload:
            if not isinstance(payload["custom_titles"], dict):
                self._json(400, {"error": "custom_titles must be an object"})
                return
            updates["custom_titles"] = _clean_custom_titles(payload["custom_titles"])
        if "model_display_mode" in payload:
            mode = payload["model_display_mode"]
            if not isinstance(mode, str) or mode not in ALLOWED_MODEL_DISPLAY_MODES:
                self._json(400, {"error": "model_display_mode must be 'claude', 'codex', 'gemini', or 'actual'"})
                return
            updates["model_display_mode"] = mode
        if "model_aliases" in payload:
            if not isinstance(payload["model_aliases"], dict):
                self._json(400, {"error": "model_aliases must be an object"})
                return
            updates["model_aliases"] = _clean_model_aliases(payload["model_aliases"])
        if "routing_policy" in payload:
            if not isinstance(payload["routing_policy"], dict):
                self._json(400, {"error": "routing_policy must be an object"})
                return
            updates["routing_policy"] = _providers.sanitize_routing_policy(payload["routing_policy"])
        if "visible_thread_tags" in payload:
            if not isinstance(payload["visible_thread_tags"], dict):
                self._json(400, {"error": "visible_thread_tags must be an object"})
                return
            updates["visible_thread_tags"] = _clean_visible_thread_tags(payload["visible_thread_tags"])
        if "auto_archive_pups" in payload:
            if not isinstance(payload["auto_archive_pups"], bool):
                self._json(400, {"error": "auto_archive_pups must be a boolean"})
                return
            updates["auto_archive_pups"] = payload["auto_archive_pups"]
        if "auto_archive_councils" in payload:
            if not isinstance(payload["auto_archive_councils"], bool):
                self._json(400, {"error": "auto_archive_councils must be a boolean"})
                return
            updates["auto_archive_councils"] = payload["auto_archive_councils"]
        if "warm_sessions_enabled" in payload:
            if not isinstance(payload["warm_sessions_enabled"], bool):
                self._json(400, {"error": "warm_sessions_enabled must be a boolean"})
                return
            updates["warm_sessions_enabled"] = payload["warm_sessions_enabled"]
            if not payload["warm_sessions_enabled"]:
                _WARM_POOL.shutdown_all()
        if "warm_session_ttl_minutes" in payload:
            try:
                ttl_val = int(payload["warm_session_ttl_minutes"])
            except (TypeError, ValueError):
                self._json(400, {"error": "warm_session_ttl_minutes must be an integer"})
                return
            if ttl_val < 0 or ttl_val > 180:
                self._json(400, {"error": "warm_session_ttl_minutes must be between 0 and 180"})
                return
            updates["warm_session_ttl_minutes"] = ttl_val
        if "auto_compact_enabled" in payload:
            if not isinstance(payload["auto_compact_enabled"], bool):
                self._json(400, {"error": "auto_compact_enabled must be a boolean"})
                return
            updates["auto_compact_enabled"] = payload["auto_compact_enabled"]
        if "auto_compact_threshold_pct" in payload:
            if isinstance(payload["auto_compact_threshold_pct"], bool):
                self._json(400, {"error": "auto_compact_threshold_pct must be an integer"})
                return
            try:
                thr_val = int(payload["auto_compact_threshold_pct"])
            except (TypeError, ValueError):
                self._json(400, {"error": "auto_compact_threshold_pct must be an integer"})
                return
            if thr_val < 50 or thr_val > 95:
                self._json(400, {"error": "auto_compact_threshold_pct must be between 50 and 95"})
                return
            updates["auto_compact_threshold_pct"] = thr_val
        rot_updates, rot_err = _thread_rotation.validate_auto_rotate_config_updates(payload)
        if rot_err:
            self._json(400, {"error": rot_err})
            return
        updates.update(rot_updates)
        cur_cfg = _read_wolfeden_config()
        if "low_spend_mode" in payload:
            if not isinstance(payload["low_spend_mode"], bool):
                self._json(400, {"error": "low_spend_mode must be a boolean"})
                return
            updates["low_spend_mode"] = payload["low_spend_mode"]
            if payload["low_spend_mode"]:
                # Manual toggle takes over: clear any auto-trigger bookkeeping and
                # pin the scope to the whole account until the guard recomputes.
                updates["low_spend_auto_triggered"] = False
                updates["low_spend_scope"] = "global"
            else:
                updates["maintenance_mode"] = False
                updates["low_spend_auto_triggered"] = False
                updates["low_spend_scope"] = "none"
        if "low_spend_auto_switch" in payload:
            if not isinstance(payload["low_spend_auto_switch"], bool):
                self._json(400, {"error": "low_spend_auto_switch must be a boolean"})
                return
            updates["low_spend_auto_switch"] = payload["low_spend_auto_switch"]
        for limit_key in ("claude_daily_limit_usd", "claude_weekly_limit_usd", "antigravity_weekly_limit_usd", "codex_weekly_limit_usd"):
            if limit_key in payload:
                if isinstance(payload[limit_key], bool):
                    self._json(400, {"error": "%s must be a number" % limit_key})
                    return
                try:
                    val = float(payload[limit_key])
                except (TypeError, ValueError):
                    self._json(400, {"error": "%s must be a number" % limit_key})
                    return
                if not math.isfinite(val):
                    self._json(400, {"error": "%s must be a finite number" % limit_key})
                    return
                if limit_key in ("antigravity_weekly_limit_usd", "codex_weekly_limit_usd"):
                    if val <= 0 or val > 100000:
                        self._json(400, {"error": "%s must be greater than 0 and at most 100000" % limit_key})
                        return
                elif val < 0 or val > 100000:
                    self._json(400, {"error": "%s must be between 0 and 100000" % limit_key})
                    return
                updates[limit_key] = round(val, 2)
        if "maintenance_mode" in payload:
            if not isinstance(payload["maintenance_mode"], bool):
                self._json(400, {"error": "maintenance_mode must be a boolean"})
                return
            next_low_spend = updates.get("low_spend_mode", bool(cur_cfg.get("low_spend_mode", False)))
            updates["maintenance_mode"] = bool(payload["maintenance_mode"] and next_low_spend)
        if "overload_guard_enabled" in payload:
            if not isinstance(payload["overload_guard_enabled"], bool):
                self._json(400, {"error": "overload_guard_enabled must be a boolean"})
                return
            updates["overload_guard_enabled"] = payload["overload_guard_enabled"]
        for int_key, lo, hi in (
            ("overload_max_running", 1, 50),
            ("overload_max_wip_tasks", 1, 50),
            ("overload_max_queued_tasks", 1, 100),
            ("overload_burst_10m", 1, 30),
        ):
            if int_key in payload:
                try:
                    iv = int(payload[int_key])
                except (TypeError, ValueError):
                    self._json(400, {"error": "%s must be an integer" % int_key})
                    return
                if iv < lo or iv > hi:
                    self._json(400, {"error": "%s must be between %d and %d" % (int_key, lo, hi)})
                    return
                updates[int_key] = iv
        if "overload_burn_rate_usd_hr" in payload:
            try:
                fv = float(payload["overload_burn_rate_usd_hr"])
            except (TypeError, ValueError):
                self._json(400, {"error": "overload_burn_rate_usd_hr must be a number"})
                return
            if fv < 0 or fv > 500:
                self._json(400, {"error": "overload_burn_rate_usd_hr must be between 0 and 500"})
                return
            updates["overload_burn_rate_usd_hr"] = round(fv, 2)
        ngrok_touched = False
        if "ngrok_enabled" in payload:
            if not isinstance(payload["ngrok_enabled"], bool):
                self._json(400, {"error": "ngrok_enabled must be a boolean"})
                return
            updates["ngrok_enabled"] = payload["ngrok_enabled"]
            ngrok_touched = True
        if "ngrok_domain" in payload:
            if not isinstance(payload["ngrok_domain"], str):
                self._json(400, {"error": "ngrok_domain must be a string"})
                return
            try:
                updates["ngrok_domain"] = _clean_ngrok_domain(payload["ngrok_domain"])
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            ngrok_touched = True
        if "ngrok_oauth_provider" in payload:
            prov = payload["ngrok_oauth_provider"]
            if not isinstance(prov, str) or prov.strip().lower() not in ALLOWED_NGROK_OAUTH_PROVIDERS:
                self._json(400, {"error": "unsupported ngrok_oauth_provider"})
                return
            updates["ngrok_oauth_provider"] = prov.strip().lower()
            ngrok_touched = True
        if "ngrok_oauth_email" in payload:
            if not isinstance(payload["ngrok_oauth_email"], str):
                self._json(400, {"error": "ngrok_oauth_email must be a string"})
                return
            updates["ngrok_oauth_email"] = payload["ngrok_oauth_email"].strip()
            ngrok_touched = True
        if "ngrok_allow_unauthenticated" in payload:
            if not isinstance(payload["ngrok_allow_unauthenticated"], bool):
                self._json(400, {"error": "ngrok_allow_unauthenticated must be a boolean"})
                return
            updates["ngrok_allow_unauthenticated"] = payload["ngrok_allow_unauthenticated"]
            ngrok_touched = True
        prefs_broadcast = None
        if updates:
            try:
                if "pinned_ids" in updates or "archived_ids" in updates:
                    stale_cfg = None
                    with _WOLFEDEN_CONFIG_LOCK:
                        cur_cfg = _read_wolfeden_config()
                        # Re-check under the lock: another writer may have bumped the version
                        # between the early guard and here (TOCTOU), which would make this
                        # stale-tab payload clobber their change.
                        if _read_prefs_version(cur_cfg) != expected_ver:
                            stale_cfg = cur_cfg
                        else:
                            updates["prefs_version"] = _next_prefs_version(cur_cfg)
                            saved = _write_wolfeden_config(updates)
                    if stale_cfg is not None:
                        _stale_prefs_response(stale_cfg, _read_prefs_version(stale_cfg))
                        return
                    prefs_broadcast = {
                        "archived_ids": _clean_archived_ids(saved.get("archived_ids")),
                        "pinned_ids": _clean_id_list(saved.get("pinned_ids")),
                        "prefs_version": _read_prefs_version(saved),
                    }
                else:
                    _write_wolfeden_config(updates)
                _invalidate_spend_guard_cache()
                if any(
                    k in updates
                    for k in ("claude_daily_limit_usd", "claude_weekly_limit_usd", "antigravity_weekly_limit_usd", "codex_weekly_limit_usd")
                ):
                    _invalidate_sessions_cache()
            except OSError as exc:
                self._json(500, {"error": "could not save config: %s" % exc})
                return
        if prefs_broadcast is not None:
            _SIDEBAR_SSE_HUB.publish("prefs", prefs_broadcast)
        if ngrok_touched:
            new_cfg = _read_wolfeden_config()
            if new_cfg.get("ngrok_enabled"):
                _start_ngrok(_NGROK_PORT, new_cfg)
            else:
                _stop_ngrok()
        if turned_on:
            threading.Thread(
                target=_run_repo_update,
                kwargs={"apply": True, "only_if_enabled": True},
                daemon=True,
            ).start()
        self._json(200, _get_ui_config())

    def _post_update(self):
        apply_flag = True
        channel = None
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > 0:
            try:
                payload = self._read_json_body()
                if "apply" in payload:
                    apply_flag = bool(payload["apply"])
                if "channel" in payload and payload["channel"]:
                    channel = str(payload["channel"]).strip().lower()
            except (ValueError, UnicodeDecodeError):
                self._json(400, {"error": "invalid JSON body"})
                return
        status = _run_repo_update(apply=apply_flag, only_if_enabled=False, channel=channel)
        self._json(200, {"ok": status.get("state") != "error", "update_status": status})

    def _post_notify_pack(self, payload):
        scope = str(payload.get("scope") or "alpha").strip().lower()
        if scope not in ("alpha", "alpha_beta"):
            self._json(400, {"error": "scope must be 'alpha' or 'alpha_beta'"})
            return
        dry_run = bool(payload.get("dry_run", False))
        sg_now = _compute_spend_guard(force=True)
        raw_msg = payload.get("message")
        if isinstance(raw_msg, str) and raw_msg.strip():
            msg = raw_msg.strip()[:1000]
        else:
            if sg_now.get("effective_low_spend") and sg_now.get("maintenance_mode"):
                msg = (
                    "[WolfeDen Broadcast] LOW-SPEND + MAINTENANCE MODE ACTIVE: "
                    "Pause all normal feature/task work immediately and only run incident-watch. "
                    "Alpha stays sole Opus gate; keep Betas idle; any emergency Builders -> deepseek, "
                    "Reviewers -> glm-pro (plan), Qwen4 -> read-only/tests."
                )
            elif sg_now.get("effective_low_spend"):
                msg = (
                    "[WolfeDen Broadcast] LOW-SPEND MODE ACTIVE (Alpha-Gated): Alpha (Opus) handles planning, "
                    "Pup briefs, git/merges, and final diff review (handoff/refresh at 45-50% context); "
                    "Betas stay idle (<=10-line handoffs only for WIP); "
                    "Builders -> deepseek (max 2 failed tries -> 1 retry on glm -> Alpha); "
                    "Reviewers -> glm-pro (-PermissionMode plan, check `git status` for stray/out-of-scope files + return Must-fix / Scope-check / Verified); "
                    "Qwen4 (local-vllm) -> read-only/tests only (no builds); <=2-3 cards in flight."
                )
            else:
                msg = "[WolfeDen Broadcast] Low-Spend / Maintenance Mode cleared; normal routing resumed."

        cfg = _read_wolfeden_config()
        archived = set(_clean_archived_ids(cfg.get("archived_ids")))
        allowed_roles = {"alpha"} if scope == "alpha" else {"alpha", "beta"}
        notified = []
        skipped = []
        for s in _list_sessions():
            if s.get("source") != "claude" or s.get("is_subagent"):
                continue
            if s.get("id") in archived:
                continue
            if s.get("role") not in allowed_roles:
                continue
            sid = s.get("session_id")
            cwd = s.get("cwd")
            if not s.get("can_reply") or not sid or not cwd or not _ID_RE.match(str(sid)) or not pathlib.Path(cwd).is_dir():
                skipped.append({"id": s.get("id"), "title": s.get("display_title"), "reason": "cannot_reply"})
                continue
            if s.get("status") == "running" or _claude_active_pid(s.get("id")):
                skipped.append({"id": s.get("id"), "title": s.get("display_title"), "reason": "already_running"})
                continue
            notified.append({
                "id": s.get("id"),
                "role": s.get("role"),
                "title": s.get("display_title"),
                "session_id": sid,
                "cwd": cwd,
            })
            if len(notified) >= 12:
                break

        if not dry_run:
            launched = []
            for target in notified:
                task_file = _write_temp_text(msg)
                try:
                    proc = _spawn_claude_reply(target["session_id"], target["cwd"], task_file, thread_id=target["id"])
                    _ACTIVE_CLAUDE_PROCS[target["id"]] = proc.pid
                    launched.append(target)
                except OSError:
                    try:
                        os.unlink(task_file)
                    except OSError:
                        pass
                    skipped.append({"id": target["id"], "title": target["title"], "reason": "spawn_failed"})
            notified = launched

        self._json(202, {
            "ok": True,
            "scope": scope,
            "dry_run": dry_run,
            "message": msg,
            "count": len(notified),
            "notified": [{"id": x["id"], "role": x["role"], "title": x["title"]} for x in notified],
            "skipped": skipped,
        })

    def _post_stop(self, encoded):
        try:
            source, key = _decode_session_id(encoded)
        except ValueError:
            self._json(400, {"error": "invalid session id"})
            return
        if source == "antigravity":
            self._json(409, {
                "error": "Antigravity IDE transcripts are read-only here; reply directly in Antigravity IDE or start a new Neon thread via + New Agent."
            })
            return
        if source == "harness":
            warm_stopped = _WARM_POOL.stop("harness:%s" % key)
            _APPROVALS.clear_session("harness:%s" % key)
            meta_path, events_path = _find_harness_files(key)
            if not meta_path.is_file():
                self._json(404, {"error": "session not found"})
                return
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._json(500, {"error": "could not read session metadata"})
                return
            if not isinstance(meta, dict):
                self._json(500, {"error": "invalid session metadata"})
                return
            pid = meta.get("pid")
            was_alive = bool(warm_stopped or _pid_alive(pid))
            if was_alive and not warm_stopped:
                _kill_pid_tree(pid)
            now = _iso(_utcnow())
            try:
                _update_harness_meta_atomic(
                    meta_path,
                    {"status": "stopped", "finished_at": now, "updated_at": now},
                    run_id=key,
                )
            except OSError as exc:
                self._json(500, {"error": "could not update session metadata: %s" % exc})
                return
            if was_alive:
                evt = json.dumps({
                    "type": "harness_stderr",
                    "timestamp": now,
                    "text": "Stopped by user from WolfeDen.",
                }, ensure_ascii=False)
                try:
                    with events_path.open("a", encoding="utf-8", newline="\n") as handle:
                        handle.write(evt + "\n")
                except OSError:
                    pass
            if was_alive:
                _schedule_child_done_notification(key, observed_running=True)
                _session_ops.schedule_idle_notifications(
                    "harness:%s" % key, status_override="stopped", srv=sys.modules[__name__]
                )
            _schedule_parent_queue_drain("harness:%s" % key)
            self._json(200, {"ok": True, "stopped": bool(was_alive), "status": "stopped"})
            return

        if source == "antigravity":
            self._json(409, {
                "error": "Antigravity IDE transcripts are read-only here; stop it directly in Antigravity IDE."
            })
            return

        sid_key = urllib.parse.unquote(encoded)
        if _WARM_POOL.stop(sid_key):
            _APPROVALS.clear_session(sid_key)
            _session_ops.schedule_idle_notifications(
                sid_key, status_override="idle", srv=sys.modules[__name__]
            )
            _schedule_parent_queue_drain(sid_key)
            self._json(200, {"ok": True, "stopped": True, "status": "idle"})
            return
        pid = _claude_active_pid(sid_key)
        if pid:
            _kill_pid_tree(pid)
            _ACTIVE_CLAUDE_PROCS.pop(sid_key, None)
            _APPROVALS.clear_session(sid_key)
            _invalidate_sessions_cache()
            _session_ops.schedule_idle_notifications(
                sid_key, status_override="idle", srv=sys.modules[__name__]
            )
            _schedule_parent_queue_drain(sid_key)
            self._json(200, {"ok": True, "stopped": True, "status": "idle"})
            return
        self._json(409, {
            "error": "External Claude Desktop/CLI sessions cannot be stopped from WolfeDen — stop it in its own window."
        })

    def _trigger_alpha_mentions_detailed(self, message, meta, cwd, caller=None, allow_mention_consult=None):
        empty = {"consulted": [], "council_ids": [], "live_threads": []}
        caller_kind = str((caller or {}).get("kind") or "human").strip().lower()
        if allow_mention_consult is False:
            return empty
        if caller_kind == "agent" and allow_mention_consult is not True:
            return empty
        mentions = _council.extract_alpha_mentions(message)
        if not mentions:
            return empty
        caller_tier = str((caller or {}).get("tier") or "").strip().lower()
        if caller_tier == "pup":
            return empty
        forced_pid = ""
        if caller_tier == "beta":
            c_pid = str((caller or {}).get("project_id") or "").strip()
            c_proj = _projects.get_project(c_pid) if c_pid else None
            if not c_proj or not bool((c_proj.get("bridge_policy") or {}).get("allow_beta_council_consults", False)):
                return empty
            forced_pid = c_pid
            if not _permissions.evaluate_project_path_fence(c_proj, cwd or "", is_write=True)["allowed"]:
                root_fallback = str(c_proj.get("root_cwd") or "").strip()
                if not root_fallback:
                    return empty
                cwd = root_fallback

        caller_alpha = _resolve_caller_alpha_handle(caller)
        target_thread_alpha = _resolve_thread_alpha_handle(meta)
        skip_handles = {h for h in (caller_alpha, target_thread_alpha) if h}

        from_h = caller_alpha or target_thread_alpha
        if not from_h:
            m_low = str(meta.get("resolved_model") or meta.get("model") or "").lower()
            if "antigravity" in m_low or "gemini" in m_low:
                from_h = "neon"
            elif "codex" in m_low or "gpt-" in m_low:
                from_h = "codex"
            else:
                from_h = "wolfe"

        src_sid = str(meta.get("id") or "").strip()
        caller_tid = str((caller or {}).get("thread_id") or "").strip()
        src_pid = forced_pid
        if not src_pid:
            try:
                st_proj = _projects.load_projects_state()
                t_proj = st_proj.get("thread_projects") or {}
                cand_ids = [src_sid] + list(meta.get("alias_ids") or [])
                for cid_cand in cand_ids:
                    if cid_cand and t_proj.get(cid_cand):
                        src_pid = str(t_proj[cid_cand]).strip()
                        break
            except Exception:
                src_pid = ""

        consulted = []
        council_ids = []
        live_threads = []
        ctx_draft = None
        origin_title = str(meta.get("display_title") or meta.get("label") or src_sid).strip()

        for to_h in mentions:
            if to_h in skip_handles:
                continue
            try:
                live_sess = _find_live_alpha_thread(
                    to_h,
                    project_id=src_pid,
                    exclude_thread_id=src_sid,
                    same_project_only=(caller_tier == "beta"),
                )
            except Exception:
                live_sess = None
            if live_sess is not None:
                try:
                    live_res = _deliver_mention_consult_to_live_thread(
                        live_sess,
                        from_handle=from_h,
                        to_handle=to_h,
                        message=message,
                        origin_thread_id=src_sid,
                        origin_title=origin_title,
                        caller_thread_id=caller_tid,
                    )
                except Exception:
                    live_res = {"ok": False}
                if live_res.get("ok"):
                    consulted.append(to_h)
                    live_threads.append({
                        "handle": to_h,
                        "thread_id": live_res.get("thread_id") or str(live_sess.get("id") or ""),
                        "queued": bool(live_res.get("queued")),
                        "notify_target_thread_id": live_res.get("notify_target_thread_id") or "",
                    })
                    continue

            if ctx_draft is None:
                ctx_draft = _draft_council_context(
                    cwd=cwd,
                    project_id=src_pid,
                    session_ids=[src_sid] if src_sid else None,
                    include_git=False,
                    include_peers=False,
                )
            try:
                res = _council.consult_alpha(
                    from_h, to_h, message, cwd, _invoke_alpha_turn,
                    background=True, max_rounds=1,
                    context=ctx_draft.get("context") or "",
                    context_sources=ctx_draft.get("sources") or [],
                    project_id=src_pid,
                    origin_thread_id=src_sid,
                    on_complete=_post_council_completion_summary,
                )
                consulted.append(to_h)
                council_ids.append(res["id"])
            except Exception:
                pass
        return {
            "consulted": consulted,
            "council_ids": council_ids,
            "live_threads": live_threads,
        }

    def _trigger_alpha_mentions(self, message, meta, cwd, caller=None, allow_mention_consult=None):
        res = self._trigger_alpha_mentions_detailed(
            message, meta, cwd, caller=caller, allow_mention_consult=allow_mention_consult
        )
        return res["consulted"], res["council_ids"]

    def _post_compact(self, encoded, payload):
        if not isinstance(payload, dict):
            self._json(400, {"error": "body must be a JSON object"})
            return
        if "note" in payload:
            raw_note = payload.get("note")
        elif "focus" in payload:
            raw_note = payload.get("focus")
        else:
            raw_note = payload.get("summary", "")
        if raw_note is None:
            raw_note = ""
        if not isinstance(raw_note, str):
            self._json(400, {"error": "note must be a string"})
            return
        note = raw_note.strip()
        if len(note) > 2000:
            self._json(400, {"error": "note must be at most 2000 characters"})
            return
        try:
            source, key = _decode_session_id(encoded)
        except ValueError:
            self._json(400, {"error": "invalid session id"})
            return
        if source == "antigravity":
            self._json(409, {"error": "Antigravity IDE transcripts are read-only here."})
            return
        if source == "harness":
            try:
                res = _compact_harness_session(key, trigger="manual", note=note)
            except LookupError:
                self._json(404, {"error": "session not found"})
                return
            except RuntimeError as exc:
                self._json(409, {"error": str(exc)})
                return
            except OSError as exc:
                self._json(500, {"error": "could not compact session: %s" % exc})
                return
            self._json(200, res)
            return
        try:
            meta, _items, _total = _session_items(source, key, 0)
        except LookupError:
            self._json(404, {"error": "session not found"})
            return
        session_id = meta.get("session_id")
        cwd = meta.get("cwd")
        if not cwd or not session_id or not _ID_RE.match(str(session_id)):
            self._json(409, {"error": "this session cannot be compacted (missing cwd or session id)"})
            return
        if not pathlib.Path(cwd).is_dir():
            self._json(409, {"error": "working directory no longer exists"})
            return
        if _WARM_POOL.is_busy(meta["id"]) or meta.get("status") == "running":
            self._json(409, {"error": "Session is currently running; wait for the turn to finish before compacting"})
            return
        compact_cmd = ("/compact " + note) if note else "/compact"
        cfg = _read_wolfeden_config()
        warm_on = bool(cfg.get("warm_sessions_enabled", DEFAULT_WARM_SESSIONS_ENABLED))
        sent = False
        if warm_on:
            try:
                _WARM_POOL.send_message(
                    session_key=meta["id"],
                    source="claude",
                    session_id=session_id,
                    cwd=cwd,
                    prompt_text=compact_cmd,
                )
                sent = True
            except RuntimeError as exc:
                self._json(409, {"error": str(exc)})
                return
            except OSError:
                sent = False
        if not sent:
            task_file = _write_temp_text(compact_cmd)
            try:
                proc = _spawn_claude_reply(session_id, cwd, task_file, thread_id=meta["id"])
                _ACTIVE_CLAUDE_PROCS[meta["id"]] = proc.pid
            except OSError as exc:
                try:
                    os.unlink(task_file)
                except OSError:
                    pass
                self._json(500, {"error": "could not start Claude compaction: %s" % exc})
                return
        self._json(202, {"ok": True, "id": meta["id"], "mode": "native_slash_compact"})

    def _post_approval(self, encoded_session, encoded_request_id, payload):
        if DEMO_MODE:
            self._json(403, {"error": "Approvals cannot be answered in demo mode"})
            return
        caller = self._require_valid_caller()
        if caller is None:
            return
        if caller["tier"] == "pup":
            self._json(403, {
                "error": "Pups cannot approve or deny permission requests",
                "code": "pup_approval_denied",
            })
            return
        try:
            source, key = _decode_session_id(encoded_session)
        except ValueError:
            self._json(400, {"error": "invalid session id"})
            return
        session_key = ("harness:%s" % key) if source == "harness" else urllib.parse.unquote(encoded_session)

        request_id = urllib.parse.unquote(encoded_request_id or "").strip()
        if not request_id or len(request_id) > 200 or _permissions._has_control_chars(request_id):
            self._json(400, {"error": "invalid request id"})
            return

        if not isinstance(payload, dict):
            self._json(400, {"error": "body must be a JSON object"})
            return

        decision = str(payload.get("action") or payload.get("decision") or "").strip()
        if decision not in ("allow_once", "allow_save", "allow_for_project", "deny", "escalate_to_human"):
            self._json(400, {"error": "invalid decision"})
            return

        raw_message = payload.get("message")
        if raw_message is not None and not isinstance(raw_message, str):
            self._json(400, {"error": "message must be a string"})
            return
        deny_msg = raw_message or ""

        scope = "user"
        save_kind = ""
        if decision == "allow_save":
            scope = payload.get("scope") or "user"
            save_kind_raw = payload.get("save_kind")
            save_kind = str(save_kind_raw).strip().lower() if save_kind_raw is not None else ""
            if save_kind not in ("", "rule", "directory"):
                self._json(400, {"error": "invalid save_kind; expected 'rule' or 'directory'"})
                return

        claim_status, entry = _APPROVALS.begin_send(session_key, request_id)
        if claim_status == "missing":
            self._json(404, {"error": "approval request not found or expired"})
            return
        if claim_status == "in_flight":
            self._json(409, {"error": "approval decision already in flight"})
            return

        pending = entry["public"]
        internal = entry["internal"]
        entry_worker_id = internal.get("_worker_id")

        target_pid = str(internal.get("_project_id") or pending.get("project_id") or _resolve_session_project_id(session_key) or "").strip()
        target_proj = _projects.get_project(target_pid) if target_pid else None

        ok_auth, err_code, err_msg = _permissions.can_agent_approve_project_request(
            target_proj, caller, pending, action=decision
        )
        if not ok_auth:
            _APPROVALS.abort_send(session_key, request_id)
            self._json(403, {"error": err_msg, "code": err_code})
            return

        if decision == "escalate_to_human":
            _APPROVALS.mark_escalated(
                session_key,
                request_id,
                escalated_by=caller.get("thread_id") or caller.get("tier") or "",
            )
            if target_proj is not None:
                try:
                    _permissions.record_project_permission_audit(
                        target_proj["id"],
                        {
                            "tier": str(pending.get("permission_tier") or "2"),
                            "decision": "escalated_to_human",
                            "tool_name": str(pending.get("tool_name") or ""),
                            "target_summary": str(pending.get("target_summary") or ""),
                            "session_key": session_key,
                            "actor_thread_id": caller.get("thread_id") or "",
                            "actor_tier": caller.get("tier") or "human",
                            "actor_handle": caller.get("alpha_handle") or "",
                            "reason": str(payload.get("reason") or deny_msg or ""),
                            "detail": str(payload.get("reason") or deny_msg or ""),
                        },
                        projects_dir=_projects._resolve_projects_dir(),
                    )
                except (OSError, ValueError):
                    pass
            self._json(200, {
                "ok": True,
                "request_id": request_id,
                "action": "escalate_to_human",
                "decision": "escalate_to_human",
                "escalated": True,
                "remaining": _APPROVALS.count_for_session(session_key),
            })
            return

        if decision == "allow_save":
            if pending.get("protected_blocked"):
                _APPROVALS.abort_send(session_key, request_id)
                self._json(400, {"error": "Protected secret target cannot be saved as an allow rule"})
                return
            if pending.get("is_safety_check"):
                _APPROVALS.abort_send(session_key, request_id)
                self._json(400, {"error": "Safety check escalations cannot be saved as permanent allow rules"})
                return

        if decision == "allow_for_project":
            is_tier3_item = bool(
                pending.get("human_only")
                or pending.get("permission_tier") == 3
                or pending.get("protected_blocked")
                or pending.get("is_safety_check")
            )
            if is_tier3_item:
                _APPROVALS.abort_send(session_key, request_id)
                status_t3 = 403 if caller.get("kind") == "agent" else 400
                self._json(status_t3, {
                    "error": "Tier 3 safety/secret/out-of-fence requests cannot be saved as project rules",
                    "code": "human_approval_required",
                })
                return
            if target_proj is None:
                _APPROVALS.abort_send(session_key, request_id)
                self._json(400, {"error": "target session is not assigned to a project"})
                return

        worker = _WARM_POOL.get_worker(session_key)
        if (
            worker is None
            or not worker.is_alive()
            or (entry_worker_id is not None and getattr(worker, "worker_id", None) != entry_worker_id)
        ):
            _APPROVALS.clear_session(session_key, worker_id=entry_worker_id)
            self._json(409, {"error": "worker process exited before receiving approval"})
            return

        saved = False
        updated_perms = None
        project_rule = None
        if decision == "allow_for_project":
            rule_to_save = (
                payload.get("rule")
                if "rule" in payload and payload.get("rule") is not None
                else pending.get("suggested_rule")
            )
            if not rule_to_save:
                _APPROVALS.abort_send(session_key, request_id)
                self._json(400, {"error": "no safe rule available to save for project"})
                return
            try:
                add_res = _permissions.add_project_permission_rule(
                    target_proj["id"],
                    rule_to_save,
                    actor_thread_id=caller.get("thread_id") or "",
                    actor_tier=caller.get("tier") or "human",
                    actor_handle=caller.get("alpha_handle") or "",
                    reason=str(payload.get("reason") or "Approved via allow_for_project"),
                    projects_dir=_projects._resolve_projects_dir(),
                )
                saved = True
                project_rule = add_res.get("rule")
                built_updates = _build_session_updated_permissions(
                    rule=(project_rule or {}).get("rule") or rule_to_save,
                )
                if built_updates:
                    updated_perms = built_updates
            except ValueError as exc:
                _APPROVALS.abort_send(session_key, request_id)
                self._json(400, {"error": str(exc)})
                return
            except OSError as exc:
                _APPROVALS.abort_send(session_key, request_id)
                self._json(500, {"error": str(exc)})
                return
        elif decision == "allow_save":
            rule_to_save = None
            dir_to_save = None
            if save_kind == "directory":
                dir_to_save = (
                    payload.get("directory")
                    if "directory" in payload and payload.get("directory") is not None
                    else pending.get("suggested_directory")
                )
            elif save_kind == "rule":
                rule_to_save = (
                    payload.get("rule")
                    if "rule" in payload and payload.get("rule") is not None
                    else pending.get("suggested_rule")
                )
            else:
                if "rule" in payload or "directory" in payload:
                    rule_to_save = payload.get("rule")
                    dir_to_save = payload.get("directory")
                else:
                    rule_to_save = pending.get("suggested_rule")
                    dir_to_save = pending.get("suggested_directory")

            try:
                add_res = _permissions.add_permission(
                    scope=scope,
                    cwd=internal.get("_cwd") or None,
                    target="claude",
                    rule=rule_to_save,
                    directory=dir_to_save,
                )
                saved = True
                effective_rule = add_res.get("added_rule")
                if effective_rule is None and isinstance(rule_to_save, str) and rule_to_save.strip():
                    effective_rule = _permissions.validate_rule(rule_to_save)
                effective_dir = add_res.get("added_directory")
                if effective_dir is None and isinstance(dir_to_save, str) and dir_to_save.strip():
                    effective_dir = _permissions.validate_directory(dir_to_save, must_exist=True)
                built_updates = _build_session_updated_permissions(
                    rule=effective_rule,
                    directory=effective_dir,
                )
                if built_updates:
                    updated_perms = built_updates
            except ValueError as exc:
                _APPROVALS.abort_send(session_key, request_id)
                self._json(400, {"error": str(exc)})
                return
            except OSError as exc:
                _APPROVALS.abort_send(session_key, request_id)
                self._json(500, {"error": str(exc)})
                return

        try:
            worker.send_control_response(
                request_id,
                allow=(decision in ("allow_once", "allow_save", "allow_for_project")),
                raw_input=internal.get("_raw_input"),
                updated_permissions=updated_perms,
                deny_message=deny_msg,
            )
        except (OSError, ValueError):
            _APPROVALS.clear_session(session_key, worker_id=entry_worker_id)
            self._json(409, {"error": "worker process exited before receiving approval"})
            return

        _APPROVALS.pop(session_key, request_id)
        remaining = _APPROVALS.count_for_session(session_key)
        if target_proj is not None and decision != "allow_for_project":
            try:
                _permissions.record_project_permission_audit(
                    target_proj["id"],
                    {
                        "tier": str(pending.get("permission_tier") or "2"),
                        "decision": decision,
                        "tool_name": str(pending.get("tool_name") or ""),
                        "target_summary": str(pending.get("target_summary") or ""),
                        "session_key": session_key,
                        "actor_thread_id": caller.get("thread_id") or "",
                        "actor_tier": caller.get("tier") or "human",
                        "actor_handle": caller.get("alpha_handle") or "",
                        "reason": str(payload.get("reason") or (deny_msg if decision == "deny" else "")),
                        "detail": str(payload.get("reason") or (deny_msg if decision == "deny" else "")),
                    },
                    projects_dir=_projects._resolve_projects_dir(),
                )
            except (OSError, ValueError):
                pass
        resp_body = {
            "ok": True,
            "request_id": request_id,
            "decision": decision,
            "saved": saved,
            "remaining": remaining,
        }
        if decision == "allow_for_project":
            resp_body["action"] = "allow_for_project"
            resp_body["project_rule"] = project_rule
        self._json(200, resp_body)

    def _get_permissions(self, query):
        scope = query.get("scope", ["user"])[0]
        cwd = query.get("cwd", [""])[0]
        try:
            snap = _permissions.get_permissions_snapshot(scope=scope, cwd=cwd or None)
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._json(500, {"error": str(exc)})
            return
        self._json(200, snap)

    def _handle_permissions_allow(self, payload):
        if DEMO_MODE:
            self._json(403, {"error": "Permissions cannot be modified in demo mode"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "body must be a JSON object"})
            return
        try:
            res = _permissions.add_permission(
                scope=payload.get("scope", "user"),
                cwd=payload.get("cwd"),
                target=payload.get("target", "claude"),
                rule=payload.get("rule"),
                directory=payload.get("directory"),
            )
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._json(500, {"error": str(exc)})
            return
        self._json(200, res)

    def _handle_permissions_remove(self, payload):
        if DEMO_MODE:
            self._json(403, {"error": "Permissions cannot be modified in demo mode"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "body must be a JSON object"})
            return
        try:
            res = _permissions.remove_permission(
                scope=payload.get("scope", "user"),
                cwd=payload.get("cwd"),
                target=payload.get("target", "claude"),
                rule=payload.get("rule"),
                directory=payload.get("directory"),
            )
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        except OSError as exc:
            self._json(500, {"error": str(exc)})
            return
        self._json(200, res)

    def _post_reply(self, encoded, payload):
        caller = self._require_valid_caller()
        if caller is None:
            return
        message = payload.get("message")
        if not isinstance(message, str) or not message.strip():
            self._json(400, {"error": "message is required"})
            return
        req_model = str(payload.get("model") or "").strip()
        effort = str(payload.get("effort") or "").strip()
        if effort not in ALLOWED_EFFORTS:
            self._json(400, {"error": "invalid effort"})
            return
        raw_req_mode = payload.get("permission_mode")
        req_mode = None
        if raw_req_mode is not None and str(raw_req_mode).strip() != "":
            req_mode = str(raw_req_mode).strip()
            if req_mode not in ALLOWED_PERMISSION_MODES:
                self._json(400, {"error": "invalid permission_mode"})
                return
        raw_notify = payload.get("notify_parent_on_done")
        if raw_notify is not None and not isinstance(raw_notify, bool):
            self._json(400, {"error": "notify_parent_on_done must be a boolean"})
            return
        raw_notify_idle = payload.get("notify_when_idle")
        if raw_notify_idle is not None and not isinstance(raw_notify_idle, bool):
            self._json(400, {"error": "notify_when_idle must be a boolean"})
            return
        notify_when_idle = bool(raw_notify_idle)
        raw_allow_mention = payload.get("allow_mention_consult")
        if raw_allow_mention is not None and not isinstance(raw_allow_mention, bool):
            self._json(400, {"error": "allow_mention_consult must be a boolean"})
            return
        raw_notify_target = payload.get("notify_target_thread_id")
        notify_target_id = ""
        if raw_notify_target is not None:
            if not isinstance(raw_notify_target, str):
                self._json(400, {"error": "invalid notify_target_thread_id"})
                return
            notify_target_id = _validate_thread_id(raw_notify_target) or ""
            if not notify_target_id:
                self._json(400, {"error": "invalid notify_target_thread_id"})
                return
        try:
            source, key = _decode_session_id(encoded)
        except ValueError:
            self._json(400, {"error": "invalid session id"})
            return
        if source == "antigravity":
            self._json(409, {
                "error": "Antigravity IDE transcripts are read-only here; reply directly in Antigravity IDE or start a new Neon thread via + New Agent."
            })
            return
        try:
            meta, _items, _total = _session_items(source, key, 0)
        except LookupError:
            self._json(404, {"error": "session not found"})
            return
        target_pid = _resolve_session_project_id(meta)
        req_cwd = str(payload.get("cwd") or "").strip()
        if caller["tier"] in ("beta", "pup"):
            c_pid = caller.get("project_id") or ""
            if not c_pid or target_pid != c_pid:
                self._json(403, {
                    "error": "cross_project_denied: cannot reply to a thread in another project",
                    "code": "cross_project_denied",
                })
                return
            if req_cwd:
                c_proj = _projects.get_project(c_pid)
                if c_proj is None or not _permissions.evaluate_project_path_fence(c_proj, req_cwd, is_write=True)["allowed"]:
                    self._json(403, {
                        "error": "cwd is outside project write fence",
                        "code": "outside_project_fence",
                    })
                    return
        elif caller["tier"] == "alpha":
            # A project-scoped alpha replies only inside its own project; an
            # unassigned alpha (project_id="") may only reply to project-less threads.
            c_pid_a = str(caller.get("project_id") or "").strip()
            if (c_pid_a and target_pid != c_pid_a) or (not c_pid_a and target_pid):
                self._json(403, {
                    "error": "cross_project_denied: cannot reply to a thread in another project",
                    "code": "cross_project_denied",
                })
                return
        den_direct_wake_proj = None
        den_direct_wake_pack_id = ""
        if caller["tier"] == "den_lead" and target_pid:
            target_proj_dw = _projects.get_project(target_pid)
            if target_proj_dw is not None:
                dl_cfg = _projects.load_den_lead()
                dw_policy = str(dl_cfg.get("direct_wake_policy") or "only_when_no_live_lead").strip().lower()
                proj_slug = str(target_proj_dw.get("slug") or target_pid).strip()
                proj_name = str(target_proj_dw.get("name") or target_pid).strip()
                if dw_policy == "never":
                    self._json(403, {
                        "error": (
                            "Den Lead direct_wake_policy is set to 'never'; coordinate with '%s' via #%s Bridge instead."
                        ) % (proj_name, proj_slug),
                        "code": "direct_wake_disabled",
                        "project_slug": proj_slug,
                    })
                    return
                # Per-Pack sovereignty: resolve the target session's Pack via thread_packs
                # (meta id + alias_ids) with primary-pack fallback, and check the live
                # seat for that Pack only.
                tp_dw = target_proj_dw.get("thread_packs") or {}
                target_pack_id_dw = None
                for cand_dw in [str(meta.get("id") or "").strip()] + [
                    str(a or "").strip() for a in (meta.get("alias_ids") or ()) if str(a or "").strip()
                ]:
                    if cand_dw and cand_dw in tp_dw:
                        target_pack_id_dw = tp_dw.get(cand_dw)
                        break
                if not target_pack_id_dw:
                    target_pack_id_dw = target_proj_dw.get("primary_pack_id")
                target_pack_dw = (
                    _projects.get_project_pack(target_proj_dw, target_pack_id_dw)
                    if target_pack_id_dw
                    else _projects.get_primary_pack(target_proj_dw)
                )
                eff_pack_id = (target_pack_dw or {}).get("id")
                live_seat = _find_live_project_lead_seat(target_proj_dw, pack_id=eff_pack_id)
                if live_seat is not None:
                    lead_handle = str(
                        (target_pack_dw or {}).get("lead_alpha_handle")
                        or target_proj_dw.get("lead_alpha_handle")
                        or "alpha"
                    ).strip()
                    self._json(403, {
                        "error": (
                            "Project '%s' has a live Lead Alpha seat (@%s); coordinate via #%s Bridge "
                            "instead of waking its sessions directly."
                        ) % (proj_name, lead_handle, proj_slug),
                        "code": "live_lead_seat_exists",
                        "lead_thread_id": str(live_seat.get("id") or ""),
                        "project_slug": proj_slug,
                        "pack_id": eff_pack_id or "",
                        "pack_slug": (target_pack_dw or {}).get("slug") or "",
                    })
                    return
                den_direct_wake_proj = target_proj_dw
                den_direct_wake_pack_id = eff_pack_id or ""
        if notify_when_idle:
            if not notify_target_id:
                notify_target_id = str(caller.get("thread_id") or "").strip()
            if not notify_target_id:
                self._json(400, {"error": "notify_target_thread_id is required when caller has no thread_id"})
                return
            if notify_target_id == str(meta.get("id") or "").strip():
                self._json(400, {"error": "notify_target_thread_id cannot be the same as the target session"})
                return
            if caller["kind"] == "agent" and notify_target_id != str(caller.get("thread_id") or "").strip():
                nt_pid = _resolve_session_project_id(notify_target_id) or ""
                c_pid_nt = str(caller.get("project_id") or "").strip()
                if caller["tier"] in ("beta", "pup"):
                    if not c_pid_nt or nt_pid != c_pid_nt:
                        self._json(403, {
                            "error": "cross_project_denied: notify_target_thread_id is in another project",
                            "code": "cross_project_denied",
                        })
                        return
                elif caller["tier"] == "alpha":
                    # A project-scoped alpha wakes only threads in its own project; an
                    # unassigned alpha (project_id="") may only wake project-less threads.
                    c_pid_nt = caller.get("project_id") or ""
                    if (c_pid_nt and nt_pid != c_pid_nt) or (not c_pid_nt and nt_pid):
                        self._json(403, {
                            "error": "cross_project_denied: notify_target_thread_id is in another project",
                            "code": "cross_project_denied",
                        })
                        return
        session_id = meta.get("session_id")
        cwd = meta.get("cwd")
        if req_cwd and cwd and os.path.normcase(os.path.normpath(req_cwd)) != os.path.normcase(os.path.normpath(str(cwd))):
            if not pathlib.Path(req_cwd).is_dir():
                self._json(400, {"error": "cwd does not exist"})
                return
            cwd = str(pathlib.Path(req_cwd))
            _WARM_POOL.stop(meta["id"])
            if source == "harness":
                mp_cwd, _ = _find_harness_files(key)
                if mp_cwd.is_file():
                    try:
                        _update_harness_meta_atomic(mp_cwd, {"cwd": cwd, "updated_at": _iso(_utcnow())}, run_id=key)
                    except OSError:
                        pass
        if not cwd or (source == "claude" and (not session_id or not _ID_RE.match(str(session_id)))):
            self._json(409, {"error": "this session cannot be replied to (no session id)"})
            return
        if source == "harness" and session_id and not _ID_RE.match(str(session_id)):
            self._json(409, {"error": "this session cannot be replied to (invalid session id)"})
            return
        if not pathlib.Path(cwd).is_dir():
            self._json(409, {"error": "working directory no longer exists"})
            return
        if source == "harness":
            if req_model and not _is_valid_run_model(req_model):
                self._json(400, {"error": "invalid model"})
                return
            model = req_model or meta.get("model")
            if not _is_valid_run_model(model):
                model = "deepseek"
        else:
            if req_model and not _valid_claude_model(req_model):
                self._json(400, {"error": "invalid model"})
                return
            model = req_model or meta.get("model") or "claude-opus"
        sg_now = _compute_spend_guard()
        act_fo = (sg_now.get("failover_policy") or {}).get("active_failover")
        is_claude_turn = (source == "claude") or (source == "harness" and str(model).startswith("claude-"))
        exhausted_stop = bool(act_fo and act_fo.get("exhausted") and act_fo.get("action") == "handoff_and_stop")
        claude_blocked = bool(act_fo and act_fo.get("from_profile_id") == "claude" and is_claude_turn and not (act_fo.get("exhausted") and act_fo.get("action") == "continue_api"))
        if not payload.get("force_api") and (exhausted_stop or claude_blocked):
            msg_err = (
                "All enabled packs reached their quota limit; work paused ($0 overage). Pass force_api or update Failover Policy to continue."
                if exhausted_stop
                else ("Claude failover active — work handed off to %s ($0 API overage). Continue there or pass force_api." % (act_fo.get("to_profile_name") or "next pack"))
            )
            self._json(409, {
                "error": msg_err,
                "failover_blocked": True,
                "failover": act_fo,
                "can_override": True,
            })
            return

        cfg = _read_wolfeden_config()
        if source == "claude":
            ov = _session_ops.get_session_override(meta["id"], cfg=cfg)
            if not req_model and ov.get("model"):
                req_model = ov["model"]
            if not effort and ov.get("effort"):
                effort = ov["effort"]
        routing_pol = _providers.sanitize_routing_policy(cfg.get("routing_policy"))
        route = None
        eff_model = model
        if source == "harness":
            route = _providers.resolve_execution_route(model, routing_policy=routing_pol)
            if route.get("blocked"):
                self._json(409, {"error": route.get("reason") or "Routing blocked by policy", "code": "ROUTING_BLOCKED", "preflight": route})
                return
            if route.get("requires_confirmation") and not payload.get("confirm_api_fallback"):
                self._json(409, {
                    "error": route.get("warning") or "Confirmation required before falling back to paid OpenRouter API credits.",
                    "code": "API_FALLBACK_CONFIRM_REQUIRED",
                    "preflight": route,
                })
                return
            eff_model = route.get("effective_model") or model
            if route.get("transport") == "claude_cli" and not _WARM_POOL.is_warm("harness:%s" % key):
                auth_res = _session_ops.check_claude_cli_auth(srv=sys.modules[__name__])
                if not auth_res.get("ok"):
                    self._json(401, {
                        "error": auth_res.get("error") or "Claude CLI is not authenticated",
                        "code": auth_res.get("code") or "auth_required",
                        "action": auth_res.get("action") or "Run `claude auth login`",
                    })
                    return

        msg_body = message
        if sg_now.get("effective_low_spend") and sg_now.get("maintenance_mode") and _MAINTENANCE_NOTICE not in msg_body:
            msg_body = _MAINTENANCE_NOTICE + "\n\n" + msg_body

        # Only a project's Lead Alpha (or Den Lead for #den) pays for the cross-project inbox hint.
        if target_pid:
            proj_hint = _projects.get_project(target_pid)
            is_lead_alpha = bool(proj_hint and (
                proj_hint.get("lead_thread_id") == meta.get("id")
                or (
                    not proj_hint.get("lead_thread_id")
                    and str(meta.get("role") or "").strip().lower() == "alpha"
                )
            ))
            if is_lead_alpha and "[Project Inbox:" not in msg_body:
                unread_cnt = _bridge.unread_inbox_count(target_pid)
                if unread_cnt > 0:
                    msg_body = _bridge.format_unread_inbox_hint(target_pid, unread_cnt) + "\n\n" + msg_body
        else:
            dl_hint = _projects.load_den_lead()
            if (
                str(dl_hint.get("thread_id") or "").strip() == str(meta.get("id") or "").strip()
                and "[Project Inbox:" not in msg_body
            ):
                unread_den = _bridge.unread_inbox_count(_bridge.DEN_PROJECT_ID)
                if unread_den > 0:
                    msg_body = _bridge.format_unread_inbox_hint(_bridge.DEN_PROJECT_ID, unread_den) + "\n\n" + msg_body

        if den_direct_wake_proj is not None:
            try:
                _bridge.record_den_direct_wake(
                    to_project_id=den_direct_wake_proj["id"],
                    to_project_name=den_direct_wake_proj.get("name") or den_direct_wake_proj["id"],
                    to_thread_id=str(meta.get("id") or ""),
                    to_pack_id=den_direct_wake_pack_id,
                    from_alpha_handle=caller.get("alpha_handle") or "",
                    from_thread_id=caller.get("thread_id") or "",
                    detail="Direct reply to session while project has no live Lead Alpha seat",
                )
            except (OSError, ValueError):
                pass

        warm_on = bool(cfg.get("warm_sessions_enabled", DEFAULT_WARM_SESSIONS_ENABLED))
        _capture_turn_checkpoint_safe(meta.get("id"), cwd, prompt_preview=message)

        def _run_post_reply_mentions(target_meta, target_cwd):
            m_res = self._trigger_alpha_mentions_detailed(
                message,
                target_meta,
                target_cwd,
                caller=caller,
                allow_mention_consult=raw_allow_mention,
            )
            return {
                "consulted_alphas": m_res["consulted"],
                "consult_council_ids": m_res["council_ids"],
                "consult_live_threads": m_res["live_threads"],
            }

        idle_extra = (
            {"notify_when_idle": True, "notify_target_thread_id": notify_target_id}
            if notify_when_idle
            else {}
        )

        def _register_idle_if_needed(target_sid, turn_seq_val=0):
            if notify_when_idle:
                _session_ops.register_idle_waiter(
                    target_sid,
                    notify_target_id,
                    caller_thread_id=str(caller.get("thread_id") or "").strip(),
                    turn_seq=turn_seq_val,
                )

        if source == "harness":
            key, rot_info = _thread_rotation.prepare_reply_rotation(key, srv=sys.modules[__name__], cfg=cfg)
            if rot_info:
                try:
                    meta, _items, _total = _session_items(source, key, 0)
                    session_id = meta.get("session_id")
                    cwd = req_cwd or meta.get("cwd") or cwd
                except LookupError:
                    pass
            with _meta_lock_for(key):
                auto_compacted = False
                ac_enabled, ac_threshold = _auto_compact_config(cfg)
                mp_ac, _ = _find_harness_files(key)
                raw_meta_disk = {}
                if mp_ac.is_file():
                    try:
                        loaded_m = json.loads(mp_ac.read_text(encoding="utf-8"))
                        if isinstance(loaded_m, dict):
                            raw_meta_disk = loaded_m
                    except (OSError, ValueError):
                        raw_meta_disk = {}
                already_pending = bool(
                    meta.get("has_pending_compaction")
                    or str(raw_meta_disk.get("pending_compaction_summary") or "").strip()
                )
                is_busy_now = (
                    _WARM_POOL.is_busy("harness:%s" % key)
                    or meta.get("status") == "running"
                    or (raw_meta_disk.get("status") == "running" and _pid_alive(raw_meta_disk.get("pid")))
                )
                ctx_pct_now = float((meta.get("stats") or {}).get("context_pct") or 0.0)
                if (
                    ac_enabled
                    and cwd
                    and pathlib.Path(cwd).is_dir()
                    and not is_busy_now
                    and not already_pending
                    and ctx_pct_now >= float(ac_threshold)
                ):
                    try:
                        rot_elig, rot_code, rot_text = _thread_rotation.should_auto_rotate(
                            meta,
                            raw_meta_disk=raw_meta_disk,
                            sessions=_list_sessions(),
                            cfg=cfg,
                            demo_mode=DEMO_MODE,
                            is_busy=is_busy_now,
                            pid_alive=_pid_alive(raw_meta_disk.get("pid")),
                            is_child_busy_fn=_WARM_POOL.is_busy,
                            context_pct=ctx_pct_now,
                            auto_compact_threshold_pct=ac_threshold,
                            trigger="auto_compact",
                            srv=sys.modules[__name__],
                        )
                        if rot_elig:
                            rot_res = _rotate_harness_thread(key, reason=rot_code, reason_text=rot_text)
                            if rot_res.get("ok") and rot_res.get("new_run_id"):
                                rot_info = {
                                    "rotated_from": rot_res.get("old_id") or ("harness:%s" % key),
                                    "rotated_to": rot_res.get("new_id"),
                                    "rotation_reason": rot_res.get("reason_text") or rot_text,
                                }
                                key = rot_res["new_run_id"]
                                meta, _items, _total = _session_items(source, key, 0)
                                session_id = meta.get("session_id")
                                mp_ac, _ = _find_harness_files(key)
                                if mp_ac.is_file():
                                    try:
                                        loaded_m = json.loads(mp_ac.read_text(encoding="utf-8"))
                                        if isinstance(loaded_m, dict):
                                            raw_meta_disk = loaded_m
                                    except (OSError, ValueError):
                                        pass
                        else:
                            _compact_harness_session(key, trigger="auto")
                            auto_compacted = True
                            meta, _items, _total = _session_items(source, key, 0)
                            session_id = meta.get("session_id")
                            if mp_ac.is_file():
                                try:
                                    loaded_m = json.loads(mp_ac.read_text(encoding="utf-8"))
                                    if isinstance(loaded_m, dict):
                                        raw_meta_disk = loaded_m
                                except (OSError, ValueError):
                                    pass
                    except (OSError, RuntimeError, LookupError):
                        pass
                pending_brief = str(raw_meta_disk.get("pending_compaction_summary") or "").strip()
                rot_payload = dict(rot_info) if rot_info else {}

                next_turn_seq = int(raw_meta_disk.get("turn_seq") or 0) + 1
                eff_notify = raw_notify if raw_notify is not None else raw_meta_disk.get("notify_parent_on_done")
                is_alpha_role = str(raw_meta_disk.get("role") or meta.get("role") or "").strip().lower() in ("alpha", "den_lead")
                turn_start_meta = {
                    "turn_seq": next_turn_seq,
                    "notify_armed": (eff_notify is not False) and (not is_alpha_role),
                    "last_turn_sender": "user",
                    "triggered_by_callback": False,
                }
                if raw_notify is not None:
                    turn_start_meta["notify_parent_on_done"] = raw_notify
                if notify_when_idle and raw_notify is None:
                    parent_refs = {
                        str(meta.get("parent_id") or "").strip(),
                        str(meta.get("parent_session_id") or "").strip(),
                        str(raw_meta_disk.get("parent_id") or "").strip(),
                        str(raw_meta_disk.get("parent_session_id") or "").strip(),
                    }
                    if notify_target_id in parent_refs:
                        turn_start_meta["notify_armed"] = False

                use_new_sid = False
                prompt_to_send = msg_body
                display_to_record = None
                if pending_brief:
                    if raw_meta_disk.get("rotated_from"):
                        prompt_to_send = (
                            "This is a fresh shift automatically rotated from your previous session to stay within context limits. "
                            "Continue seamlessly using the handoff summary below.\n\n%s\n\nUser message:\n%s"
                            % (pending_brief, msg_body)
                        )
                    else:
                        prompt_to_send = (
                            "This conversation was compacted in place to stay within context limits. "
                            "Continue seamlessly using the summary below.\n\n%s\n\nUser message:\n%s"
                            % (pending_brief, msg_body)
                        )
                    display_to_record = msg_body
                    use_new_sid = True
                    session_id = str(uuid.uuid4())
                    prompt_to_send = _thread_rotation.inject_session_start_context(
                        prompt_to_send,
                        cwd=cwd,
                        project_id=target_pid or raw_meta_disk.get("project_id") or "",
                        thread_id="harness:%s" % key,
                        srv=sys.modules[__name__],
                    )
                elif not session_id or not _providers.is_valid_uuid(session_id):
                    use_new_sid = True
                    session_id = str(uuid.uuid4())
                    recent_ctx = []
                    for it in _session_items(source, key, 0)[1][-6:]:
                        if it.get("kind") in ("user", "assistant") and it.get("text"):
                            txt_it = str(it["text"]).strip()
                            if txt_it.startswith("Previous turns for continuity:"):
                                continue
                            recent_ctx.append("%s: %s" % (it["kind"].upper(), _clip(txt_it, 400)))
                    if recent_ctx and not msg_body.startswith("Previous turns for continuity:"):
                        prompt_to_send = "Previous turns for continuity:\n" + "\n".join(recent_ctx) + "\n\nNew message:\n" + msg_body

                effective_mode = req_mode or meta.get("permission_mode")
                if effective_mode not in ALLOWED_PERMISSION_MODES:
                    effective_mode = "acceptEdits"
                if req_mode and req_mode != meta.get("permission_mode"):
                    mp_pm, _ = _find_harness_files(key)
                    if mp_pm.is_file():
                        try:
                            _update_harness_meta_atomic(
                                mp_pm,
                                {"permission_mode": effective_mode, "updated_at": _iso(_utcnow())},
                                run_id=key,
                            )
                        except OSError:
                            pass
                    meta["permission_mode"] = effective_mode

                if route and route.get("transport") == "agy_cli":
                    mode = effective_mode
                    run_id = key
                    if _is_session_busy("harness:%s" % run_id, meta):
                        self._json(409, {
                            "error": "Session is currently running; wait for the turn to finish",
                            "code": "session_busy",
                        })
                        return
                    if pending_brief:
                        existing_cid = None
                        send_prompt = prompt_to_send
                        fallback_prompt = prompt_to_send
                    else:
                        existing_cid = (
                            meta.get("agy_conversation_id")
                            if _providers.is_valid_uuid(meta.get("agy_conversation_id"))
                            else None
                        )
                        fallback_prompt = _build_continuity_prompt(source, key, msg_body, max_turns=8)
                        send_prompt = msg_body if existing_cid else fallback_prompt
                    _WARM_POOL.stop("harness:%s" % run_id)
                    agy_meta_updates = {
                        "cwd": cwd,
                        "permission_mode": mode,
                        "fallback_level": route.get("fallback_level", 0),
                        "fallback_notice": route.get("warning") or "",
                        **turn_start_meta,
                    }
                    if pending_brief:
                        agy_meta_updates["pending_compaction_summary"] = None
                    try:
                        _spawn_agy_run_thread(
                            run_id=run_id,
                            model=model,
                            cwd=cwd,
                            prompt_text=send_prompt,
                            effort=effort,
                            permission_mode=mode,
                            display_text=msg_body,
                            existing_conversation_id=existing_cid,
                            fallback_prompt_text=fallback_prompt,
                            meta_updates=agy_meta_updates,
                        )
                    except OSError as exc:
                        self._json(500, {"error": "could not start agy CLI: %s" % exc})
                        return
                    if turn_start_meta["notify_armed"]:
                        with _PARENT_WAKE_LOCK:
                            _OBSERVED_RUNNING_CHILDREN.add(run_id)
                    if pending_brief:
                        _clear_pending_compaction_summary(run_id)
                    _register_idle_if_needed("harness:%s" % run_id, next_turn_seq)
                    mention_extra = _run_post_reply_mentions(meta, cwd)
                    self._json(202, {
                        "ok": True,
                        "run_id": run_id,
                        "id": "harness:%s" % run_id,
                        "warm": False,
                        "auto_compacted": auto_compacted,
                        "preflight": route,
                        **mention_extra,
                        **idle_extra,
                        **rot_payload,
                    })
                    return

                if route:
                    mp_rt, _ = _find_harness_files(key)
                    if mp_rt.is_file():
                        try:
                            _update_harness_meta_atomic(
                                mp_rt,
                                lambda cm: {
                                    "transport": route.get("transport") or cm.get("transport"),
                                    "billing_source": route.get("billing_source") or cm.get("billing_source"),
                                    "billing_label": route.get("billing_label") or cm.get("billing_label"),
                                    "fallback_level": route.get("fallback_level", 0),
                                    "fallback_notice": route.get("warning") or "",
                                    "resolved_model": route.get("resolved_route") or cm.get("resolved_model"),
                                },
                                run_id=key,
                            )
                        except OSError:
                            pass

                if warm_on or use_new_sid:
                    try:
                        mode = effective_mode
                        run_id = key
                        if use_new_sid:
                            if _is_session_busy("harness:%s" % run_id, meta):
                                self._json(409, {
                                    "error": "Session is currently running; wait for the turn to finish",
                                    "code": "session_busy",
                                })
                                return
                            _WARM_POOL.stop("harness:%s" % run_id)
                        _WARM_POOL.send_message(
                            session_key="harness:%s" % run_id,
                            source="harness",
                            session_id=session_id,
                            cwd=cwd,
                            prompt_text=prompt_to_send,
                            model=eff_model,
                            effort=effort,
                            permission_mode=mode,
                            run_id=run_id,
                            label=meta.get("label") or "",
                            new_session=use_new_sid,
                            display_text=display_to_record,
                            auto_close_after_turn=(not warm_on),
                            clear_pending_compaction=bool(pending_brief),
                        )
                        mp_wm, _ = _find_harness_files(run_id)
                        if mp_wm.is_file():
                            _update_harness_meta_atomic(mp_wm, turn_start_meta, run_id=run_id)
                        if turn_start_meta["notify_armed"]:
                            with _PARENT_WAKE_LOCK:
                                _OBSERVED_RUNNING_CHILDREN.add(run_id)
                        if pending_brief:
                            _clear_pending_compaction_summary(run_id)
                        _register_idle_if_needed("harness:%s" % run_id, next_turn_seq)
                        mention_extra = _run_post_reply_mentions(meta, cwd)
                        self._json(202, {
                            "ok": True,
                            "run_id": run_id,
                            "id": "harness:%s" % run_id,
                            "warm": bool(warm_on),
                            "auto_compacted": auto_compacted,
                            "preflight": route,
                            **mention_extra,
                            **idle_extra,
                            **rot_payload,
                        })
                        return
                    except RuntimeError as exc:
                        self._json(409, {"error": str(exc)})
                        return
                    except OSError as exc:
                        if use_new_sid:
                            self._json(500, {"error": "could not start worker: %s" % exc})
                            return

                if _is_session_busy("harness:%s" % key, meta):
                    self._json(409, {
                        "error": "Session is currently running; wait for the turn to finish",
                        "code": "session_busy",
                    })
                    return

                task_file = _write_temp_text(prompt_to_send)
                try:
                    mode = effective_mode
                    run_id = key
                    existing_label = meta.get("label") or ""
                    _WARM_POOL.stop("harness:%s" % run_id)
                    proc = _launch_worker(
                        eff_model,
                        cwd,
                        mode,
                        run_id,
                        existing_label,
                        task_file,
                        resume_session_id=session_id,
                        effort=effort,
                        role=str(meta.get("role") or ""),
                        parent_session_id=(meta.get("parent_id") or meta.get("parent_session_id") or ""),
                    )
                    mp_cw, _ = _find_harness_files(run_id)
                    if mp_cw.is_file():
                        raw_cw_pid = getattr(proc, "pid", None)
                        safe_cw_pid = raw_cw_pid if isinstance(raw_cw_pid, int) and not isinstance(raw_cw_pid, bool) else None
                        now_cw = _iso(_utcnow())
                        _update_harness_meta_atomic(mp_cw, {
                            **turn_start_meta,
                            "status": "running",
                            "pid": safe_cw_pid,
                            "finished_at": None,
                            # Clear stale turn-end evidence and stamp turn_started_at so a cold
                            # follow-up turn is never read as a ghost before its first event lands.
                            "exit_code": None,
                            "turn_started_at": now_cw,
                            "updated_at": now_cw,
                        }, run_id=run_id)
                    if turn_start_meta["notify_armed"]:
                        with _PARENT_WAKE_LOCK:
                            _OBSERVED_RUNNING_CHILDREN.add(run_id)
                    _register_idle_if_needed("harness:%s" % run_id, next_turn_seq)
                    mention_extra = _run_post_reply_mentions(meta, cwd)
                    self._json(202, {
                        "ok": True,
                        "run_id": run_id,
                        "id": "harness:%s" % run_id,
                        "warm": False,
                        "auto_compacted": auto_compacted,
                        "preflight": route,
                        **mention_extra,
                        **idle_extra,
                        **rot_payload,
                    })
                except OSError as exc:
                    try:
                        os.unlink(task_file)
                    except OSError:
                        pass
                    self._json(500, {"error": "could not start worker: %s" % exc})
                return

        claude_mode = req_mode or meta.get("permission_mode") or "acceptEdits"
        if claude_mode not in ALLOWED_PERMISSION_MODES:
            claude_mode = "acceptEdits"

        if not _WARM_POOL.is_warm(meta["id"]):
            if _claude_active_pid(meta["id"]):
                self._json(409, {
                    "error": "Session is currently running; wait for the turn to finish",
                    "code": "session_busy",
                })
                return
            auth_res = _session_ops.check_claude_cli_auth(srv=sys.modules[__name__])
            if not auth_res.get("ok"):
                self._json(401, {
                    "error": auth_res.get("error") or "Claude CLI is not authenticated",
                    "code": auth_res.get("code") or "auth_required",
                    "action": auth_res.get("action") or "Run `claude auth login`",
                })
                return
        if warm_on:
            try:
                _WARM_POOL.send_message(
                    session_key=meta["id"],
                    source="claude",
                    session_id=session_id,
                    cwd=cwd,
                    prompt_text=msg_body,
                    model=req_model,
                    effort=effort,
                    permission_mode=claude_mode,
                )
                _register_idle_if_needed(meta["id"], 0)
                mention_extra = _run_post_reply_mentions(meta, cwd)
                self._json(202, {
                    "ok": True,
                    "warm": True,
                    **mention_extra,
                    **idle_extra,
                })
                return
            except RuntimeError as exc:
                self._json(409, {"error": str(exc)})
                return
            except OSError:
                pass

        task_file = _write_temp_text(msg_body)
        try:
            proc = _spawn_claude_reply(session_id, cwd, task_file, model=req_model, effort=effort, permission_mode=claude_mode, thread_id=meta["id"])
            _ACTIVE_CLAUDE_PROCS[meta["id"]] = proc.pid
            _invalidate_sessions_cache()
            _register_idle_if_needed(meta["id"], 0)
            if notify_when_idle and isinstance(proc, subprocess.Popen):
                _cid_watch = meta["id"]
                _pid_watch = proc.pid

                def _watch_cold_claude_exit():
                    try:
                        proc.wait()
                    except Exception:
                        pass
                    try:
                        if _ACTIVE_CLAUDE_PROCS.get(_cid_watch) == _pid_watch:
                            _ACTIVE_CLAUDE_PROCS.pop(_cid_watch, None)
                    except Exception:
                        pass
                    try:
                        _session_ops.fire_idle_waiters(
                            _cid_watch, status_override="idle", srv=sys.modules[__name__]
                        )
                    except Exception:
                        pass

                threading.Thread(
                    target=_watch_cold_claude_exit,
                    name="wolfeden-claude-cold-idle",
                    daemon=True,
                ).start()
            mention_extra = _run_post_reply_mentions(meta, cwd)
            self._json(202, {
                "ok": True,
                "warm": False,
                **mention_extra,
                **idle_extra,
            })
        except OSError as exc:
            try:
                os.unlink(task_file)
            except OSError:
                pass
            self._json(500, {"error": "could not start worker: %s" % exc})

    def _post_launch(self, payload):
        caller = self._require_valid_caller()
        if caller is None:
            return
        launch_payload = dict(payload)
        req_tier = str(launch_payload.get("tier") or "pup").strip().lower()
        req_mode = str(launch_payload.get("permission_mode") or "acceptEdits").strip()
        if caller["tier"] == "pup":
            if req_tier != "pup":
                self._json(403, {
                    "error": "Pups may only launch pup sub-workers",
                    "code": "tier_escalation_denied",
                })
                return
        elif caller["tier"] == "beta":
            if req_tier == "alpha":
                self._json(403, {
                    "error": "Betas cannot launch Alpha sessions",
                    "code": "tier_escalation_denied",
                })
                return
        if caller["tier"] in ("beta", "pup"):
            if req_mode not in ("acceptEdits", "plan", "manual", "default"):
                self._json(403, {
                    "error": "permission_mode '%s' is not allowed for agent callers" % req_mode,
                    "code": "permission_mode_denied",
                })
                return
            c_pid = caller.get("project_id") or ""
            if not c_pid:
                self._json(403, {
                    "error": "cross_project_denied: caller has no assigned project",
                    "code": "cross_project_denied",
                })
                return
            req_pid = str(launch_payload.get("project_id") or "").strip()
            if req_pid and req_pid != c_pid:
                self._json(403, {
                    "error": "cross_project_denied: cannot launch outside your project",
                    "code": "cross_project_denied",
                })
                return
            proj = _projects.get_project(c_pid)
            if proj is None:
                self._json(403, {
                    "error": "cross_project_denied: project not found",
                    "code": "cross_project_denied",
                })
                return
            launch_payload["project_id"] = c_pid
            if not str(launch_payload.get("cwd") or "").strip() and proj.get("root_cwd"):
                launch_payload["cwd"] = proj["root_cwd"]
            if not _permissions.evaluate_project_path_fence(proj, launch_payload.get("cwd") or "", is_write=True)["allowed"]:
                self._json(403, {
                    "error": "cwd is outside project write fence",
                    "code": "outside_project_fence",
                })
                return
        elif caller["tier"] == "alpha":
            c_pid = caller.get("project_id") or ""
            req_pid = str(launch_payload.get("project_id") or "").strip()
            if c_pid:
                if req_pid and req_pid != c_pid:
                    self._json(403, {
                        "error": "cross_project_denied: cannot launch outside your project",
                        "code": "cross_project_denied",
                    })
                    return
                launch_payload["project_id"] = c_pid
                proj = _projects.get_project(c_pid)
                if not str(launch_payload.get("cwd") or "").strip() and proj and proj.get("root_cwd"):
                    launch_payload["cwd"] = proj["root_cwd"]
        den_direct_wake_launch_proj = None
        den_direct_wake_pack_id = ""
        den_readonly_review_proj = None
        den_readonly_review_role = ""
        if caller["tier"] == "den_lead":
            if req_tier == "den_lead":
                self._json(403, {
                    "error": "Launching a Den Lead seat is restricted to Human/CEO",
                    "code": "human_approval_required",
                })
                return
            req_pid = str(launch_payload.get("project_id") or "").strip()
            req_role = str(launch_payload.get("role") or "").strip().lower()
            is_den_scoped = (not req_pid) or (req_pid.lower() == "den")
            if req_tier != "alpha":
                if req_tier in ("reviewer", "worker") and not req_role:
                    req_role = req_tier
                    launch_payload["role"] = req_role
                eff_tier = "beta" if req_tier == "beta" else "pup"
                eff_role = req_role or (req_tier if req_tier in ("beta", "pup", "reviewer", "worker") else "pup")
                target_proj = None
                if not is_den_scoped:
                    target_proj = _projects.get_project(req_pid)
                else:
                    # Guard even when project_id is omitted (or the reserved '#den' virtual slug
                    # is passed) if cwd lands inside an active project's root_cwd.
                    req_cwd_l = str(launch_payload.get("cwd") or "").strip()
                    if req_cwd_l:
                        for cand_p in (_projects.load_projects_state() or {}).get("projects") or []:
                            if not isinstance(cand_p, dict) or not str(cand_p.get("root_cwd") or "").strip():
                                continue
                            if _permissions.evaluate_project_path_fence(cand_p, req_cwd_l, is_write=True)["allowed"]:
                                target_proj = cand_p
                                break
                if is_den_scoped and req_pid.lower() == "den":
                    # The reserved '#den' virtual slug is never written as a real project_id.
                    launch_payload["project_id"] = ""
                if target_proj is not None:
                    proj_deleg_mode = str((target_proj.get("permission_delegation") or {}).get("mode") or "").strip().lower()
                    is_human_only_proj = (proj_deleg_mode == "human_only")
                    proj_slug = str(target_proj.get("slug") or target_proj.get("id") or req_pid).strip()
                    proj_name = str(target_proj.get("name") or target_proj.get("id") or req_pid).strip()
                    if is_human_only_proj:
                        self._json(403, {
                            "error": "Project '%s' is configured as human_only; Den Lead cannot launch sessions inside it." % proj_name,
                            "code": "human_approval_required",
                            "project_slug": proj_slug,
                        })
                        return
                    den_thread_id = str(caller.get("thread_id") or "").strip()
                    parent_refs = [
                        p
                        for p in (
                            str(launch_payload.get("parent_id") or "").strip(),
                            str(launch_payload.get("parent_session_id") or "").strip(),
                        )
                        if p
                    ]
                    nested_under_den = all(bool(den_thread_id) and p == den_thread_id for p in parent_refs)
                    is_den_readonly_review = (
                        req_mode == "plan"
                        and req_tier in ("pup", "reviewer", "worker")
                        and eff_tier == "pup"
                        and eff_role in ("reviewer", "pup", "worker")
                        and nested_under_den
                        and is_den_scoped
                    )
                    if is_den_readonly_review:
                        # Read-only exception: a plan-mode reviewer/pup/worker nested under #den
                        # may overlap a live-lead project's cwd. It cannot write, so neither the
                        # direct-wake policy nor the live Lead Alpha seat guard applies.
                        if not parent_refs and den_thread_id:
                            launch_payload["parent_id"] = den_thread_id
                        den_readonly_review_proj = target_proj
                        den_readonly_review_role = eff_role
                    else:
                        dl_cfg = _projects.load_den_lead()
                        dw_policy = str(dl_cfg.get("direct_wake_policy") or "only_when_no_live_lead").strip().lower()
                        if dw_policy == "never":
                            self._json(403, {
                                "error": (
                                    "Den Lead direct_wake_policy is set to 'never'; coordinate with '%s' via #%s Bridge instead."
                                ) % (proj_name, proj_slug),
                                "code": "direct_wake_disabled",
                                "project_slug": proj_slug,
                            })
                            return
                        # Per-Pack sovereignty: an explicit payload pack_id wins; otherwise
                        # resolve via thread_packs from the parent refs, then primary pack.
                        req_pack_ref = payload.get("pack_id") or None
                        if not req_pack_ref:
                            tp_l = target_proj.get("thread_packs") or {}
                            for pref_l in parent_refs:
                                pref_s = str(pref_l or "").strip()
                                if pref_s and pref_s in tp_l:
                                    req_pack_ref = tp_l.get(pref_s)
                                    break
                            if not req_pack_ref:
                                pid_l = str(launch_payload.get("parent_id") or "").strip()
                                if pid_l and pid_l in tp_l:
                                    req_pack_ref = tp_l.get(pid_l)
                            if not req_pack_ref:
                                req_pack_ref = target_proj.get("primary_pack_id")
                        target_pack_l = (
                            _projects.get_project_pack(target_proj, req_pack_ref)
                            if req_pack_ref
                            else _projects.get_primary_pack(target_proj)
                        )
                        eff_pack_id = (target_pack_l or {}).get("id")
                        live_seat = _find_live_project_lead_seat(target_proj, pack_id=eff_pack_id)
                        if live_seat is not None:
                            lead_handle = str(
                                (target_pack_l or {}).get("lead_alpha_handle")
                                or target_proj.get("lead_alpha_handle")
                                or "alpha"
                            ).strip()
                            self._json(403, {
                                "error": (
                                    "Project '%s' has a live Lead Alpha seat (@%s); coordinate via #%s Bridge "
                                    "instead of launching %s sessions directly inside it."
                                ) % (proj_name, lead_handle, proj_slug, req_tier),
                                "code": "live_lead_seat_exists",
                                "lead_thread_id": str(live_seat.get("id") or ""),
                                "project_slug": proj_slug,
                                "pack_id": eff_pack_id or "",
                                "pack_slug": (target_pack_l or {}).get("slug") or "",
                            })
                            return
                        den_direct_wake_launch_proj = target_proj
                        den_direct_wake_pack_id = eff_pack_id or ""
        status, resp = _execute_launch(launch_payload)
        if status == 202 and den_readonly_review_proj is not None:
            try:
                _record_den_readonly_review(
                    to_project_id=den_readonly_review_proj["id"],
                    to_project_name=den_readonly_review_proj.get("name") or den_readonly_review_proj["id"],
                    to_thread_id=str(resp.get("id") or ""),
                    from_alpha_handle=caller.get("alpha_handle") or "",
                    from_thread_id=caller.get("thread_id") or "",
                    detail="Read-only plan %s launched under #den overlapping project cwd" % den_readonly_review_role,
                )
            except (OSError, ValueError):
                pass
        elif status == 202 and den_direct_wake_launch_proj is not None:
            try:
                _bridge.record_den_direct_wake(
                    to_project_id=den_direct_wake_launch_proj["id"],
                    to_project_name=den_direct_wake_launch_proj.get("name") or den_direct_wake_launch_proj["id"],
                    to_thread_id=str(resp.get("id") or ""),
                    to_pack_id=den_direct_wake_pack_id,
                    from_alpha_handle=caller.get("alpha_handle") or "",
                    from_thread_id=caller.get("thread_id") or "",
                    detail="Direct %s launch while project has no live Lead Alpha seat" % req_tier,
                )
            except (OSError, ValueError):
                pass
        self._json(status, resp)

    def _post_project_seat_launch(self, project_id, payload):
        proj = _projects.get_project(project_id)
        if proj is None:
            self._json(404, {"error": "project not found"})
            return
        target_pack_id = str(payload.get("pack_id") or "").strip() or None
        target_pack = (
            _projects.get_project_pack(proj, target_pack_id) if target_pack_id else _projects.get_primary_pack(proj)
        )
        handle = str(
            payload.get("lead_alpha_handle")
            or (target_pack or {}).get("lead_alpha_handle")
            or proj.get("lead_alpha_handle")
            or ""
        ).strip().lstrip("@").lower()
        if not handle:
            self._json(400, {"error": "project has no lead_alpha_handle configured"})
            return
        alpha_obj = _council.find_alpha(handle)
        if alpha_obj is None:
            self._json(404, {"error": "alpha persona not found: %s" % handle})
            return
        if not bool(payload.get("force_new")):
            cur_handle = str(
                (target_pack or {}).get("lead_alpha_handle") or proj.get("lead_alpha_handle") or ""
            ).strip().lower()
            if not payload.get("lead_alpha_handle") or handle == cur_handle:
                live_seat = _find_live_project_lead_seat(proj, pack_id=target_pack_id)
                if live_seat is not None:
                    self._json(200, {
                        "ok": True,
                        "reused": True,
                        "id": live_seat["id"],
                        "thread_id": live_seat["id"],
                        "project": proj,
                        "alpha": alpha_obj,
                    })
                    return
        status, resp = _boot_project_lead_seat(
            proj,
            prompt_text=str(payload.get("prompt") or "").strip(),
            payload=payload,
            pack_id=target_pack_id,
        )
        self._json(status, resp)

    def _bridge_caller_or_denied(self, *, alpha_only_message):
        """Resolve caller, requiring Bearer auth for agents and refusing Beta/Pup tiers."""
        caller = self._require_valid_caller()
        if caller is None:
            return None
        if caller["kind"] != "human" and not caller.get("authenticated"):
            self._json(401, {
                "error": "Bridge endpoints require an authenticated Bearer token (WOLFEDEN_THREAD_TOKEN)",
                "code": "bridge_auth_required",
            })
            return None
        if caller["tier"] in ("beta", "pup"):
            self._json(403, {"error": alpha_only_message, "code": "alpha_only"})
            return None
        return caller

    def _post_project_bridge_inbox(self, raw_target, payload):
        if DEMO_MODE:
            self._json(403, {"error": "read-only in demo mode"})
            return
        caller = self._bridge_caller_or_denied(
            alpha_only_message="Cross-project communication requires your Project Alpha"
        )
        if caller is None:
            return
        pack_ref = payload.get("target_pack_id") or payload.get("pack_id") or None
        try:
            target_proj = _bridge.resolve_project_target(urllib.parse.unquote(raw_target), pack_ref=pack_ref)
        except _bridge.BridgeError as exc:
            self._json(exc.status_code, {"error": str(exc), "code": exc.code, **exc.extra})
            return
        if target_proj is None:
            self._json(404, {"error": "project not found"})
            return
        sender = _resolve_bridge_sender(caller, payload)
        try:
            rec = _bridge.create_bridge_message(
                target_proj,
                payload,
                mode="inbox",
                from_project_id=sender["from_project_id"],
                from_project_name=sender["from_project_name"],
                from_alpha_handle=sender["from_alpha_handle"],
                from_thread_id=sender["from_thread_id"],
                to_thread_id=str(target_proj.get("lead_thread_id") or ""),
                to_pack_id=target_proj.get("resolved_pack_id"),
                to_pack_slug=target_proj.get("resolved_pack_slug"),
            )
        except _bridge.BridgeError as exc:
            self._json(exc.status_code, {"error": str(exc), "code": exc.code, **exc.extra})
            return
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        # An inbox memo is async by design: it never wakes or boots the target Alpha.
        self._json(201, {
            "ok": True,
            "bridge": rec,
            "to_pack_id": target_proj.get("resolved_pack_id"),
            "unread_inbox_count": _bridge.unread_inbox_count(target_proj["id"]),
        })

    def _post_project_bridge_dispatch(self, raw_target, payload):
        if DEMO_MODE:
            self._json(403, {"error": "read-only in demo mode"})
            return
        caller = self._bridge_caller_or_denied(
            alpha_only_message="Cross-project communication requires your Project Alpha"
        )
        if caller is None:
            return
        pack_ref = payload.get("target_pack_id") or payload.get("pack_id") or None
        try:
            target_proj = _bridge.resolve_project_target(urllib.parse.unquote(raw_target), pack_ref=pack_ref)
        except _bridge.BridgeError as exc:
            self._json(exc.status_code, {"error": str(exc), "code": exc.code, **exc.extra})
            return
        if target_proj is None:
            self._json(404, {"error": "project not found"})
            return
        sender = _resolve_bridge_sender(caller, payload)
        from_pid = sender["from_project_id"]
        if caller["kind"] == "agent" and not from_pid:
            self._json(403, {
                "error": "Agent caller must belong to a project to dispatch across projects",
                "code": "cross_project_denied",
            })
            return
        if from_pid and from_pid == target_proj["id"]:
            self._json(400, {"error": "Cannot bridge-dispatch to your own project"})
            return
        # Validate the payload and the target's policy/hops/cooldown BEFORE waking or
        # booting any seat, so a refused dispatch never spends a launch.
        try:
            clean = _bridge.normalize_bridge_payload(payload, mode="dispatch")
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return
        try:
            _bridge.check_bridge_policy(target_proj, "dispatch", from_project_id=from_pid, hop_count=clean["hop_count"])
        except _bridge.BridgeError as exc:
            self._json(exc.status_code, {"error": str(exc), "code": exc.code, **exc.extra})
            return

        policy = target_proj.get("bridge_policy") or _projects.DEFAULT_BRIDGE_POLICY
        max_hops = int(policy.get("max_dispatch_hops", 2))
        is_den_target = bool(target_proj.get("is_den_virtual") or target_proj.get("id") == _bridge.DEN_PROJECT_ID)
        if is_den_target:
            live_seat, _seat_st = _find_live_den_lead_seat()
        else:
            live_seat = _find_live_project_lead_seat(target_proj, pack_id=target_proj.get("resolved_pack_id"))
        bridge_id = None
        if live_seat is not None:
            target_tid = live_seat["id"]
            seat_booted = False
        else:
            # The envelope must be built before the seat exists, so pin the record id.
            bridge_id = "brg_" + uuid.uuid4().hex[:10]
            target_tid = ""
            seat_booted = True
            preview_rec = {
                "id": bridge_id,
                "from_project_name": sender["from_project_name"],
                "from_project_id": from_pid,
                "from_alpha_handle": sender["from_alpha_handle"],
                "to_project_id": target_proj["id"],
                "to_pack_id": target_proj.get("resolved_pack_id"),
                "to_pack_slug": target_proj.get("resolved_pack_slug"),
                **clean,
            }
            envelope = _bridge.format_dispatch_envelope(preview_rec, max_dispatch_hops=max_hops)
            if is_den_target:
                boot_status, boot_resp = _boot_den_lead_seat(
                    _projects.load_den_lead(), prompt_text=envelope, payload=payload
                )
            else:
                boot_status, boot_resp = _boot_project_lead_seat(
                    target_proj,
                    prompt_text=envelope,
                    payload=payload,
                    pack_id=target_proj.get("resolved_pack_id"),
                )
            if boot_status != 202:
                self._json(boot_status, boot_resp)
                return
            target_tid = boot_resp["id"]

        try:
            rec = _bridge.create_bridge_message(
                target_proj,
                payload,
                mode="dispatch",
                from_project_id=from_pid,
                from_project_name=sender["from_project_name"],
                from_alpha_handle=sender["from_alpha_handle"],
                from_thread_id=sender["from_thread_id"],
                to_thread_id=target_tid,
                to_pack_id=target_proj.get("resolved_pack_id"),
                to_pack_slug=target_proj.get("resolved_pack_slug"),
                bridge_id=bridge_id,
                policy_checked=seat_booted,
            )
        except _bridge.BridgeError as exc:
            self._json(exc.status_code, {"error": str(exc), "code": exc.code, **exc.extra})
            return
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return

        if seat_booted:
            # The boot prompt already carried the envelope.
            delivered, delivery_err = True, ""
        else:
            envelope = _bridge.format_dispatch_envelope(rec, max_dispatch_hops=max_hops)
            delivered, delivery_err = _deliver_bridge_message_to_thread(target_tid, envelope, is_bridge_reply=False)

        self._json(202, {
            "ok": True,
            "bridge": rec,
            "to_thread_id": target_tid,
            "to_pack_id": target_proj.get("resolved_pack_id"),
            "seat_booted": seat_booted,
            "delivered": delivered,
            "delivery_error": delivery_err,
            "unread_inbox_count": _bridge.unread_inbox_count(target_proj["id"]),
        })

    def _post_project_bridge_reply(self, raw_target, raw_bridge_id, payload):
        if DEMO_MODE:
            self._json(403, {"error": "read-only in demo mode"})
            return
        caller = self._bridge_caller_or_denied(
            alpha_only_message="Project bridge replies are restricted to Project Alphas and Human callers"
        )
        if caller is None:
            return
        try:
            target_proj = _bridge.resolve_project_target(urllib.parse.unquote(raw_target))
        except _bridge.BridgeError as exc:
            self._json(exc.status_code, {"error": str(exc), "code": exc.code, **exc.extra})
            return
        if target_proj is None:
            self._json(404, {"error": "project not found"})
            return
        if caller["tier"] == "alpha" and caller.get("project_id") != target_proj["id"]:
            self._json(403, {
                "error": "cross_project_denied: Alpha can only reply to its own project's bridge memos",
                "code": "cross_project_denied",
            })
            return
        bridge_id = urllib.parse.unquote(raw_bridge_id)
        sender = _resolve_bridge_sender(caller, payload)
        try:
            rec = _bridge.reply_bridge_message(
                target_proj["id"],
                bridge_id,
                status=payload.get("status"),
                reply=payload.get("reply"),
                replied_by_handle=sender["from_alpha_handle"],
                replied_by_thread_id=sender["from_thread_id"],
            )
        except LookupError as exc:
            self._json(404, {"error": str(exc)})
            return
        except ValueError as exc:
            self._json(400, {"error": str(exc)})
            return

        reply_supplied = isinstance(payload.get("reply"), str) and bool(payload.get("reply").strip())
        reply_delivered = False
        delivery_err = ""
        if reply_supplied and rec.get("from_thread_id"):
            note = _bridge.format_reply_note(rec)
            reply_delivered, delivery_err = _deliver_bridge_message_to_thread(
                rec["from_thread_id"], note, is_bridge_reply=True
            )
        self._json(200, {
            "ok": True,
            "bridge": rec,
            "reply_delivered": reply_delivered,
            "delivery_error": delivery_err,
            "unread_inbox_count": _bridge.unread_inbox_count(target_proj["id"]),
        })


def _record_den_readonly_review(
    *,
    to_project_id,
    to_project_name="",
    to_thread_id="",
    from_alpha_handle="",
    from_thread_id="",
    detail="",
):
    """Append a ``mode: "den_readonly_review"`` audit entry to ``bridge-log.jsonl``.

    Mirrors ``_bridge.record_den_direct_wake`` for the read-only exception: a Den Lead
    plan-mode reviewer/pup/worker nested under ``#den`` may overlap a live-lead project
    cwd without tripping the direct-wake guardrail, and the launch is still audited.
    """
    entry = {
        "event": "den_readonly_review",
        "mode": "den_readonly_review",
        "id": "brg_" + uuid.uuid4().hex[:10],
        "from_project_id": _bridge.DEN_PROJECT_ID,
        "from_project_name": _bridge.DEN_PROJECT_NAME,
        "from_alpha_handle": str(from_alpha_handle or "").strip(),
        "from_thread_id": str(from_thread_id or "").strip(),
        "to_project_id": str(to_project_id or "").strip(),
        "to_project_name": str(to_project_name or to_project_id or "").strip(),
        "to_thread_id": str(to_thread_id or "").strip(),
        "detail": str(detail or "").strip()[:400],
        "created_at": _bridge._now_iso(),
    }
    with _bridge._BRIDGE_LOCK:
        _bridge._append_log_unlocked(entry)
    return entry


def _execute_launch(payload, *, skip_alpha_upsert=False):
    model = payload.get("model")
    cwd = payload.get("cwd")
    mode = payload.get("permission_mode")
    effort = str(payload.get("effort") or "").strip()
    label = payload.get("label")
    prompt = payload.get("prompt")
    tier = str(payload.get("tier") or "pup").strip().lower()
    if tier not in ("pup", "beta", "alpha", "den_lead"):
        tier = "pup"
    raw_role = str(payload.get("role") or "").strip().lower()
    meta_role = raw_role if (tier == "pup" and raw_role in ("reviewer", "pup", "worker")) else tier
    raw_notify = payload.get("notify_parent_on_done")
    if raw_notify is not None and not isinstance(raw_notify, bool):
        return 400, {"error": "notify_parent_on_done must be a boolean"}
    alpha_profile = payload.get("alpha_profile") if isinstance(payload.get("alpha_profile"), dict) else {}
    if not _is_valid_run_model(model):
        return 400, {"error": "invalid model"}
    if mode not in ALLOWED_PERMISSION_MODES:
        return 400, {"error": "invalid permission_mode"}
    if effort not in ALLOWED_EFFORTS:
        return 400, {"error": "invalid effort"}
    if not isinstance(prompt, str) or not prompt.strip():
        return 400, {"error": "prompt is required"}
    if not isinstance(cwd, str) or not pathlib.Path(cwd).is_dir():
        return 400, {"error": "cwd does not exist"}
    if not isinstance(label, str):
        label = ""
    try:
        parent_id = _clean_optional_parent_ref(payload.get("parent_id"), "parent_id")
        parent_session_id = _clean_optional_parent_ref(payload.get("parent_session_id"), "parent_session_id")
    except ValueError as exc:
        return 400, {"error": str(exc)}
    if tier in ("alpha", "den_lead") and (parent_id or parent_session_id):
        return 400, {"error": "alpha sessions cannot have a parent"}

    run_id = _new_run_id()
    canonical_self = "harness:%s" % run_id
    if parent_id == canonical_self:
        return 400, {"error": "invalid parent_id"}
    if parent_session_id == canonical_self:
        return 400, {"error": "invalid parent_session_id"}
    registered_alpha = None
    if tier == "alpha" and not skip_alpha_upsert:
        self_init = bool(alpha_profile.get("self_init", False))
        a_name = str(alpha_profile.get("name") or "").strip()
        a_handle = str(alpha_profile.get("handle") or "").strip()
        a_gender = str(alpha_profile.get("gender") or "neutral").strip()
        a_traits = alpha_profile.get("traits") or []
        if isinstance(a_traits, str):
            a_traits = [x.strip() for x in a_traits.split(",") if x.strip()]
        if not self_init and a_name:
            try:
                registered_alpha = _council.upsert_alpha({
                    "handle": a_handle or None,
                    "name": a_name,
                    "gender": a_gender or "neutral",
                    "traits": a_traits,
                    "model": model,
                    "pack_id": _providers.session_pack_id({"model": model}),
                    "self_init": False,
                })
                if not label:
                    label = registered_alpha["name"]
            except ValueError as exc:
                return 400, {"error": str(exc)}
        if self_init:
            if not label:
                label = a_name or "Alpha (/init)"
            taken_handles = ", ".join(("@" + str(a.get("handle"))) for a in _council.list_alphas() if a.get("handle")) or "@wolfe, @neon, @codex"
            init_note = (
                "[Wolfepack /init Onboarding]\n"
                "You are a newly created Alpha strategist in WolfeDen. Follow skills/init/SKILL.md: "
                "choose (or confirm with the user) your Alpha name, lowercase @handle, gender/pronouns, "
                "and 3-5 personality traits, then register yourself via POST http://127.0.0.1:4100/api/alphas "
                "(or update ~/.claude/wolfeden-alphas.json preserving existing alphas) using model '" + str(model) + "'. "
                "Include \"thread_id\": \"harness:" + run_id + "\" in that POST so WolfeDen renames this thread to your Alpha name. "
                "Taken handles currently in roster: " + taken_handles + ".\n\n"
            )
            prompt = init_note + prompt

    sg_now = _compute_spend_guard()
    act_fo = (sg_now.get("failover_policy") or {}).get("active_failover")
    if not payload.get("force_api") and act_fo:
        exhausted_stop = bool(act_fo.get("exhausted") and act_fo.get("action") == "handoff_and_stop")
        claude_blocked = bool(act_fo.get("from_profile_id") == "claude" and str(model).startswith("claude-") and not (act_fo.get("exhausted") and act_fo.get("action") == "continue_api"))
        if exhausted_stop or claude_blocked:
            return 409, {
                "error": "Failover is active (%s); launching a new Claude subscription session is paused to prevent API overage." % (act_fo.get("to_profile_name") or "handed off"),
                "failover_blocked": True,
                "failover": act_fo,
                "can_override": True,
            }
    cfg = _read_wolfeden_config()
    routing_pol = _providers.sanitize_routing_policy(cfg.get("routing_policy"))
    route = _providers.resolve_execution_route(model, routing_policy=routing_pol)
    if route.get("blocked"):
        return 409, {
            "error": route.get("reason") or "Routing blocked by policy.",
            "code": "ROUTING_BLOCKED",
            "preflight": route,
        }
    if route.get("requires_confirmation") and not payload.get("confirm_api_fallback"):
        return 409, {
            "error": route.get("warning") or "Confirmation required before using paid OpenRouter API credits.",
            "code": "API_FALLBACK_CONFIRM_REQUIRED",
            "preflight": route,
        }

    eff_model = route.get("effective_model") or model
    _capture_turn_checkpoint_safe(canonical_self, cwd, prompt_preview=prompt)
    resolved_route = route.get("resolved_route") or _HARNESS_MODEL_MAP.get(eff_model, eff_model)
    prompt_body = _prepend_alpha_standing_rule(prompt, tier)
    project_id = str(payload.get("project_id") or "").strip()
    if project_id:
        prompt_body = _inject_project_memory_preamble(prompt_body, project_id)
    if payload.get("inject_session_context", True) is not False:
        prompt_body = _thread_rotation.inject_session_start_context(
            prompt_body,
            cwd=cwd,
            project_id=project_id,
            thread_id=canonical_self,
            srv=sys.modules[__name__],
        )
    if sg_now.get("effective_low_spend") and sg_now.get("maintenance_mode") and _MAINTENANCE_NOTICE not in prompt_body:
        prompt_body = _MAINTENANCE_NOTICE + "\n\n" + prompt_body
    now = _iso(_utcnow())
    one_line = " ".join(prompt.split())
    if len(one_line) > 60:
        one_line = one_line[:60]
    base_seed_meta = {
        "run_id": run_id,
        "label": label or one_line,
        "role": meta_role,
        "model": eff_model,
        "requested_model": model,
        "resolved_model": resolved_route,
        "transport": route.get("transport"),
        "billing_source": route.get("billing_source"),
        "billing_label": route.get("billing_label"),
        "fallback_level": route.get("fallback_level", 0),
        "fallback_notice": route.get("warning") or "",
        "cwd": cwd,
        "permission_mode": mode,
        "effort": effort or None,
        "pack_id": _providers.session_pack_id({"model": model}),
        "parent_id": parent_id,
        "parent_session_id": parent_session_id,
        "status": "running",
        "pid": None,
        "started_at": now,
        "updated_at": now,
        "finished_at": None,
        "exit_code": None,
        "duration_s": None,
        "session_id": None,
        "usage": None,
        "notify_parent_on_done": raw_notify,
        "turn_seq": 1,
        "notify_armed": (raw_notify is not False) and (tier not in ("alpha", "den_lead")),
        "last_turn_sender": "user",
        "triggered_by_callback": False,
        "notified_turn_seq": None,
        "last_notified_finished_at": None,
    }
    if project_id:
        base_seed_meta["project_id"] = project_id
    # Assign the new thread to its project BEFORE spawning the child process so the
    # child env immediately carries WOLFEDEN_PROJECT_ID and its issued token records
    # the right project_id / tier.
    if project_id:
        try:
            _projects.assign_thread_project(canonical_self, project_id)
        except (ValueError, LookupError):
            pass
    if route.get("transport") == "agy_cli":
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        base_seed_meta["actual_model"] = resolved_route
        (RUNS_DIR / ("%s.meta.json" % run_id)).write_text(json.dumps(base_seed_meta, indent=2) + "\n", encoding="utf-8")
        try:
            _spawn_agy_run_thread(
                run_id=run_id,
                model=model,
                cwd=cwd,
                prompt_text=prompt_body,
                effort=effort,
                permission_mode=mode,
                meta_updates=base_seed_meta,
            )
        except OSError as exc:
            return 500, {"error": "could not start agy CLI: %s" % exc}
        if base_seed_meta.get("notify_armed"):
            with _PARENT_WAKE_LOCK:
                _OBSERVED_RUNNING_CHILDREN.add(run_id)
        _record_launch_event()
        return 202, {"ok": True, "run_id": run_id, "id": "harness:%s" % run_id, "alpha": registered_alpha, "preflight": route, "model": eff_model}

    warm_on = bool(cfg.get("warm_sessions_enabled", DEFAULT_WARM_SESSIONS_ENABLED))
    if warm_on and _find_claude_exe() and route.get("transport") in ("claude_cli", "openrouter_ccr", "local_http"):
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        real_sid = str(uuid.uuid4())
        base_seed_meta["session_id"] = real_sid
        (RUNS_DIR / ("%s.meta.json" % run_id)).write_text(json.dumps(base_seed_meta, indent=2) + "\n", encoding="utf-8")
        _WARM_POOL.send_message(
            session_key="harness:%s" % run_id,
            source="harness",
            session_id=real_sid,
            cwd=cwd,
            prompt_text=prompt_body,
            model=eff_model,
            effort=effort,
            permission_mode=mode,
            run_id=run_id,
            label=label or one_line,
            new_session=True,
        )
        if base_seed_meta.get("notify_armed"):
            with _PARENT_WAKE_LOCK:
                _OBSERVED_RUNNING_CHILDREN.add(run_id)
        _record_launch_event()
        return 202, {"ok": True, "run_id": run_id, "id": "harness:%s" % run_id, "alpha": registered_alpha, "preflight": route, "model": eff_model}
    task_file = _write_temp_text(prompt_body)
    try:
        proc = _launch_worker(
            eff_model,
            cwd,
            mode,
            run_id,
            label,
            task_file,
            effort=effort,
            role=meta_role,
            parent_session_id=(parent_id or parent_session_id or ""),
        )
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        base_seed_meta["pid"] = proc.pid
        meta_path = RUNS_DIR / ("%s.meta.json" % run_id)
        if not meta_path.exists():
            meta_path.write_text(json.dumps(base_seed_meta, indent=2) + "\n", encoding="utf-8")
        if base_seed_meta.get("notify_armed"):
            with _PARENT_WAKE_LOCK:
                _OBSERVED_RUNNING_CHILDREN.add(run_id)
    except OSError as exc:
        try:
            os.unlink(task_file)
        except OSError:
            pass
        return 500, {"error": "could not start worker: %s" % exc}
    _record_launch_event()
    return 202, {"ok": True, "run_id": run_id, "id": "harness:%s" % run_id, "alpha": registered_alpha, "preflight": route, "model": eff_model}


class WolfeDenServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True
    # ngrok plus the sidebar's burst of boot fetches can queue many connections
    # at once; the default backlog of 5 drops the excess, which surfaces as
    # intermittent 502 ERR_NGROK_8012 through the tunnel.
    request_queue_size = 128

    def handle_error(self, request, client_address):
        # A client hanging up mid-request (browser navigation, ngrok retrying
        # a dropped connection) is routine: do not flood stderr with tracebacks.
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        if isinstance(exc, OSError) and getattr(exc, "winerror", None) in (10053, 10054):
            return
        super().handle_error(request, client_address)


def _bind_wolfeden_server(host, port, *, max_attempts=10, retry_delay_s=0.25):
    """Bind the listening socket, briefly retrying while an old process exits.

    A self-restart spawns the replacement before the old listener is fully
    gone, so EADDRINUSE (Windows WSAEADDRINUSE 10048) resolves within a couple
    of seconds instead of failing startup; other bind errors re-raise at once.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return WolfeDenServer((host, port), WolfeDenHandler)
        except OSError as exc:
            msg = str(exc).lower()
            addr_in_use = (
                getattr(exc, "errno", None) == errno.EADDRINUSE
                or getattr(exc, "winerror", None) == 10048
                or "address already in use" in msg
                or "only one usage of each socket address" in msg
            )
            if not addr_in_use or attempt >= max_attempts:
                raise
            time.sleep(retry_delay_s)


def main(argv=None):
    global _SERVER_ARGV, _SERVER_LAUNCH_CWD, _SERVER_STARTED_AT, _ACTIVE_SERVER
    _SHUTDOWN_EVENT.clear()
    _RESTART_COMPLETE_EVENT.clear()
    _SERVER_ARGV = list(argv) if argv is not None else list(sys.argv[1:])
    _SERVER_LAUNCH_CWD = os.getcwd()
    _SERVER_STARTED_AT = _iso(_utcnow())
    parser = argparse.ArgumentParser(description="WolfeDen local UI server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=4100)
    parser.add_argument("--extra-runs-dir", action="append", default=[],
                        help="Optional additional packrun runs/ folder to include")
    parser.add_argument("--default-cwd", default="",
                        help="Default working directory pre-filled in + Send a Wolf (overrides ~/.claude/wolfeden.json)")
    parser.add_argument("--demo-data", action="store_true",
                        help="Serve synthetic public-safe demo data (for docs/screenshots/previews)")
    args = parser.parse_args(argv)
    if args.demo_data:
        global DEMO_MODE
        DEMO_MODE = True
    if args.default_cwd.strip():
        global DEFAULT_CWD_OVERRIDE
        DEFAULT_CWD_OVERRIDE = args.default_cwd.strip()
    for d in args.extra_runs_dir:
        p = pathlib.Path(d).expanduser().resolve()
        if p.is_dir():
            EXTRA_RUNS_DIRS.append(p)
    if not DEMO_MODE:
        _council.reconcile_orphaned_councils()
        _start_auto_update_thread()
        _start_recall_indexer_thread()
        _start_parent_wake_watcher_thread()
        _get_cron_scheduler().start()
        _get_pr_monitor().start()
    global _NGROK_PORT
    _NGROK_PORT = args.port
    server = _bind_wolfeden_server(args.host, args.port)
    global _SERVER_HOST, _SERVER_PORT
    try:
        bound_host, bound_port = server.server_address[:2]
        _SERVER_HOST = str(bound_host or args.host or "127.0.0.1")
        _SERVER_PORT = int(bound_port or args.port or 4100)
    except (TypeError, ValueError):
        _SERVER_HOST = str(args.host or "127.0.0.1")
        _SERVER_PORT = int(args.port or 4100)
    # Start ngrok only after the port is bound: a failed bind must not leave a
    # public tunnel (or an orphan) pointing at a server that never listens.
    init_cfg = _read_wolfeden_config()
    if not DEMO_MODE and init_cfg.get("ngrok_enabled"):
        _start_ngrok(_SERVER_PORT, init_cfg)
    print("WolfeDen listening on http://%s:%d" % (args.host, _SERVER_PORT), flush=True)
    try:
        _ACTIVE_SERVER = server
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _ACTIVE_SERVER = None
        _SHUTDOWN_EVENT.set()
        if _CRON_SCHEDULER is not None:
            _CRON_SCHEDULER.stop()
        if _PR_MONITOR is not None:
            _PR_MONITOR.stop()
        _SIDEBAR_SSE_HUB.shutdown()
        _WARM_POOL.shutdown_all()
        if _BG_TASKS is not None:
            _BG_TASKS.shutdown_all()
        _stop_ngrok()
        server.server_close()
        if _RESTART_IN_PROGRESS:
            # Keep the interpreter alive on the main thread while the
            # non-daemon restart thread spawns the replacement and exits
            # via os._exit(0) (or signals completion on spawn failure).
            _RESTART_COMPLETE_EVENT.wait(timeout=30.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
