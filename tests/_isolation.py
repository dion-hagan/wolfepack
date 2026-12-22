"""Test-isolation sandbox for the wolfepack/wolfeden test suite.

Importing this module does two things:

1. Exposes :func:`install_test_sandbox`, which redirects every module-level
   state path in ``packages/wolfeden`` away from the live ``~/.wolfepack``,
   ``~/.claude`` and ``~/.gemini`` directories and into a throwaway temp dir.
2. Records the *real* home directories (before anything is redirected) so tests
   can assert that live state is never read or mutated.

The sandbox is installed eagerly by ``tests/__init__.py`` and ``tests/conftest.py``
so that it is in place before any test module is collected.
"""

from __future__ import annotations

import atexit
import importlib
import os
import pathlib
import shutil
import sys
import tempfile

# --------------------------------------------------------------------------
# Repo / package layout
# --------------------------------------------------------------------------

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"

if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

# --------------------------------------------------------------------------
# Real (live) home state, captured once at import time
# --------------------------------------------------------------------------


def _discover_os_user_home() -> pathlib.Path | None:
    """Return the true OS account home even when Gate 0 sandboxed HOME/USERPROFILE."""
    try:
        if os.name == "nt":
            import ctypes

            buf = ctypes.create_unicode_buffer(260)
            # CSIDL_PROFILE = 0x0028 (real Windows user profile dir, ignores USERPROFILE env)
            if ctypes.windll.shell32.SHGetFolderPathW(None, 0x0028, None, 0, buf) == 0 and buf.value:
                return pathlib.Path(buf.value).resolve()
        else:
            import pwd

            pw_dir = pwd.getpwuid(os.getuid()).pw_dir
            if pw_dir:
                return pathlib.Path(pw_dir).resolve()
    except Exception:
        return None
    return None


REAL_HOME = pathlib.Path.home().resolve()
REAL_OS_HOME = _discover_os_user_home() or REAL_HOME
REAL_WOLFE_DIR = REAL_HOME / ".wolfepack"
REAL_CLAUDE_DIR = REAL_HOME / ".claude"
REAL_GEMINI_DIR = REAL_HOME / ".gemini"
REAL_CODEX_DIR = REAL_HOME / ".codex"

_LIVE_HOME_CANDIDATES = (
    (REAL_HOME,) if REAL_OS_HOME == REAL_HOME else (REAL_HOME, REAL_OS_HOME)
)
_LIVE_BASES = tuple(
    home / dotdir
    for home in _LIVE_HOME_CANDIDATES
    for dotdir in (".wolfepack", ".claude", ".gemini", ".codex")
)


def is_under_live_home_state(path) -> bool:
    """True when ``path`` is, or lives inside, one of the live home directories."""
    try:
        resolved = pathlib.Path(path).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return False
    if _SANDBOX_ROOT is not None and (resolved == _SANDBOX_ROOT or _SANDBOX_ROOT in resolved.parents):
        return False
    for base in _LIVE_BASES:
        if resolved == base or base in resolved.parents:
            return True
    return False


# --------------------------------------------------------------------------
# Module attributes redirected into the sandbox
#   (module_name, attribute_name, path relative to the sandbox root)
# --------------------------------------------------------------------------

SANDBOXED_ATTRS = (
    ("server", "RUNTIME_TOKENS_PATH", ".wolfepack/runtime-tokens.json"),
    ("server", "WOLFEDEN_CONFIG_PATH", ".claude/wolfeden.json"),
    ("server", "RUNS_DIR", "runs"),
    ("server", "PROJECTS_DIR", ".claude/projects"),
    ("server", "CLAUDE_CREDENTIALS_PATH", ".claude/.credentials.json"),
    ("server", "WOLFEDEN_TASKS_PATH", ".claude/wolfeden-tasks.json"),
    ("server", "WOLFEDEN_OVERAGE_PATH", ".claude/wolfeden-overage.json"),
    ("server", "WOLFEDEN_CLAUDE_QUOTA_PATH", ".claude/wolfeden-claude-quota.json"),
    ("server", "WOLFEDEN_ANTIGRAVITY_QUOTA_PATH", ".claude/wolfeden-antigravity-quota.json"),
    ("server", "WOLFEDEN_CODEX_QUOTA_PATH", ".claude/wolfeden-codex-quota.json"),
    ("server", "CODEX_AUTH_PATH", ".codex/auth.json"),
    ("server", "CODEX_SESSIONS_DIR", ".codex/sessions"),
    ("server", "_LAST_HANDOFF_PATH", ".claude/wolfeden-last-handoff.md"),
    ("server", "WOLFEDEN_NGROK_LOG_PATH", ".claude/wolfeden-ngrok.log"),
    ("server", "WOLFEDEN_NGROK_PID_PATH", ".claude/wolfeden-ngrok.pid"),
    ("server", "PENDING_RESTART_RESUME_PATH", ".claude/pending-restart-resume.json"),
    ("restart_drain", "PENDING_RESTART_RESUME_PATH", ".claude/pending-restart-resume.json"),
    ("restart_drain", "_DEFAULT_PENDING_RESUME_PATH", ".claude/pending-restart-resume.json"),
    ("bg_tasks", "DEFAULT_TASKS_LOG_DIR", ".claude/wolfeden-tasks"),
    ("lan_hub", "DEFAULT_LAN_TOKEN_PATH", ".wolfepack/lan-hub-token.json"),
    ("quota_calibration", "DEFAULT_QUOTA_HISTORY_PATH", ".claude/wolfeden-quota-history.json"),
    ("projects", "PROJECTS_PATH", ".claude/wolfeden-projects.json"),
    ("projects", "PROJECTS_DIR", ".wolfepack/projects"),
    ("projects", "DEN_LEAD_PATH", ".wolfepack/den-lead.json"),
    ("projects", "_DEFAULT_PROJECTS_PATH", ".claude/wolfeden-projects.json"),
    ("projects", "_DEFAULT_PROJECTS_DIR", ".wolfepack/projects"),
    ("projects", "_DEFAULT_DEN_LEAD_PATH", ".wolfepack/den-lead.json"),
    ("bridge", "BRIDGE_LOG_PATH", ".wolfepack/bridge-log.jsonl"),
    ("bridge", "_DEFAULT_BRIDGE_LOG_PATH", ".wolfepack/bridge-log.jsonl"),
    ("council", "ALPHAS_PATH", ".claude/wolfeden-alphas.json"),
    ("council", "COUNCILS_PATH", ".claude/wolfeden-councils.json"),
    ("permissions", "CLAUDE_USER_SETTINGS_PATH", ".claude/settings.json"),
    ("permissions", "AGY_USER_SETTINGS_PATH", ".gemini/antigravity-cli/settings.json"),
    ("providers", "PROFILES_PATH", ".claude/wolfeden-profiles.json"),
    ("checkpoints", "DEFAULT_CHECKPOINTS_DIR", ".claude/wolfeden-checkpoints"),
    ("recall", "DEFAULT_RECALL_DB", ".claude/wolfeden-recall.sqlite"),
    ("scheduler", "DEFAULT_SCHEDULES_PATH", ".claude/wolfeden-schedules.json"),
    ("scheduler", "DEFAULT_SCHEDULE_LOGS_DIR", ".claude/wolfeden-schedule-logs"),
    ("janitor", "DEFAULT_JANITOR_CONFIG_PATH", ".claude/wolfeden-janitor.json"),
    ("janitor", "DEFAULT_JANITOR_AUDIT_PATH", ".claude/wolfeden-janitor-audit.jsonl"),
    ("fleet_planner", "DEFAULT_FLEET_POLICY_PATH", ".claude/wolfeden-fleet-policy.json"),
    ("fleet_planner", "DEFAULT_FLEET_AUDIT_PATH", ".wolfepack/fleet-apply-audit.jsonl"),
    ("engine_swap", "DEFAULT_ENGINE_MODE_STATE_PATH", ".wolfepack/engine-mode-state.json"),
    ("pr_monitor", "DEFAULT_PR_BINDINGS_PATH", ".claude/wolfeden-pr-bindings.json"),
    ("recommender", "_DEFAULT_CACHE_PATH", ".claude/wolfeden-openrouter-cache.json"),
    ("scaling_telemetry", "DEFAULT_TELEMETRY_PATH", ".wolfepack/scaling-telemetry.jsonl"),
    ("visual_inbox", "DEFAULT_INBOX_STATE_PATH", ".wolfepack/visual-inbox-state.json"),
    ("task_ledger", "DEFAULT_LEDGER_PATH", ".wolfepack/task-ledger.jsonl"),
    ("saved_views", "DEFAULT_SAVED_VIEWS_PATH", ".wolfepack/beads-saved-views.json"),
    ("task_recovery", "DEFAULT_INTAKE_PATH", ".wolfepack/task-intake.jsonl"),
    ("task_recovery", "DEFAULT_DROPS_LEDGER_PATH", ".wolfepack/task-drops-ledger.jsonl"),
    ("task_recovery", "DEFAULT_DROPS_SUMMARY_PATH", ".wolfepack/task-drops-summary.json"),
    ("task_recovery", "DEFAULT_RECOVERY_CONFIG_PATH", ".wolfepack/task-recovery-config.json"),
    ("queue_triage", "DEFAULT_QUEUE_PATH", ".wolfepack/thread-queues.json"),
    ("antigravity_store", "ANTIGRAVITY_BRAIN_DIR", ".gemini/antigravity/brain"),
    ("antigravity_store", "ANTIGRAVITY_CLI_BRAIN_DIR", ".gemini/antigravity-cli/brain"),
    # Alpha self-PFP avatars (wp-l4a.3): the durable ``<handle>.webp`` cache and
    # the opt-in ``avatar-config.json``. Both resolve through env vars first, so
    # they are sandboxed by attribute *and* by the env vars below.
    ("avatar_pipeline", "DEFAULT_AVATARS_DIR", ".wolfepack/avatars"),
    ("avatar_pipeline", "DEFAULT_AVATAR_CONFIG_PATH", ".wolfepack/avatar-config.json"),
)

# Env vars that, when they point at live home state, must be dropped rather than
# rewritten: the modules resolve these lazily, so a leftover value would win over
# a test's own ``mock.patch.object`` on the module-level constant.
_LIVE_HOME_ENV_VARS = (
    "WOLFEPACK_RUNTIME_TOKENS_PATH",
    "WOLFEPACK_PROJECTS_DIR",
    "WOLFEPACK_DEN_LEAD_PATH",
    "WOLFEDEN_PROJECTS_DIRS",
    "WOLFEPACK_BRIDGE_LOG_PATH",
    "WOLFEPACK_CHECKPOINTS_DIR",
    "WOLFEPACK_RECALL_DB",
    "WOLFEPACK_SCHEDULES_FILE",
    "WOLFEPACK_SCHEDULE_LOGS_DIR",
    "WOLFEPACK_TASKS_LOG_DIR",
    "WOLFEPACK_PR_BINDINGS_FILE",
    "WOLFEPACK_JANITOR_CONFIG_FILE",
    "WOLFEPACK_JANITOR_AUDIT_FILE",
    "WOLFEPACK_FLEET_POLICY_FILE",
    "WOLFEPACK_FLEET_AUDIT_FILE",
    "WOLFEPACK_ENGINE_MODE_STATE_FILE",
    "WOLFEPACK_PENDING_RESTART_RESUME_PATH",
    "WOLFEPACK_READ_BLOAT_LOG",
    "WOLFEPACK_READ_BLOAT_STATE_DIR",
    "WOLFEPACK_LAN_TOKEN_PATH",
    "WOLFEPACK_QUOTA_HISTORY_FILE",
    "WOLFEPACK_ANTIGRAVITY_QUOTA_FILE",
    "WOLFEPACK_SCALING_TELEMETRY_FILE",
    "WOLFEPACK_VISUAL_INBOX_STATE_FILE",
    "WOLFEPACK_TASK_LEDGER_PATH",
    "WOLFEPACK_THREAD_QUEUES_PATH",
    "WOLFEPACK_BEADS_SAVED_VIEWS_FILE",
    "WOLFEPACK_TASK_INTAKE_PATH",
    "WOLFEPACK_TASK_DROPS_LEDGER_PATH",
    "WOLFEPACK_TASK_DROPS_SUMMARY_PATH",
    "WOLFEPACK_TASK_RECOVERY_CONFIG_PATH",
    "WOLFEDEN_DATA_DIR",
    "PACKRUN_RUNS_DIR",
    "WOLFEPACK_RUNS_DIR",
)

# Env vars with no module-level constant behind them: safe to point at the sandbox.
_SANDBOX_ONLY_ENV_VARS = (
    ("WOLFEPACK_MEMORY_DIR", ".wolfepack/memory"),
    ("WOLFEPACK_PROPOSALS_DIR", ".wolfepack/skill-proposals"),
    ("WOLFEDEN_GATE0_AUDIT_LOG", ".wolfepack/gate0-tool-audit.jsonl"),
    ("WOLFEPACK_GATE0_AUDIT_LOG", ".wolfepack/gate0-tool-audit.jsonl"),
    ("WOLFEPACK_AVATARS_DIR", ".wolfepack/avatars"),
    ("WOLFEPACK_AVATAR_CONFIG_PATH", ".wolfepack/avatar-config.json"),
)

_SANDBOX_ROOT: pathlib.Path | None = None


def get_sandbox_root() -> pathlib.Path | None:
    """The active sandbox root, or ``None`` if it was never installed."""
    return _SANDBOX_ROOT


# Server-side in-process caches a test's setup/teardown may need to drop so
# state from one test (or one sandbox generation) never leaks into the next.
_SERVER_CACHE_RESETS = (
    "_reset_runtime_tokens_cache",
    "_invalidate_sessions_cache",
    "_invalidate_providers_cache",
    "_invalidate_skills_audit_cache",
    "_invalidate_spend_guard_cache",
    "_invalidate_basalt_online_cache",
    "_invalidate_fleet_caches",
    "_invalidate_usage_caches",
    "_invalidate_beads_cache",
    "_invalidate_harness_usage_disk_index",
    "_reset_restart_drain_state",
    "_reset_pulse_state",
    "_reset_scaling_telemetry_state",
    "_invalidate_visual_inbox_cache",
    "_reset_task_recovery_state",
    "_reset_queue_triage_state",
    "_reset_perf_metrics",
)


def reset_server_caches() -> None:
    """Invalidate every in-process cache the ``server`` module keeps.

    Fetches ``server`` from ``sys.modules`` (importing it when needed) and
    calls each reset hook that exists: the runtime-tokens cache, the
    ``_list_sessions()`` TTL cache (which also drops the worktree-runs cache),
    the providers cache and the skills-audit cache. Missing hooks are skipped.
    """
    mod = sys.modules.get("server")
    if mod is None:
        mod = importlib.import_module("server")
    for name in _SERVER_CACHE_RESETS:
        hook = getattr(mod, name, None)
        if callable(hook):
            hook()
    bs_mod = sys.modules.get("beads_store")
    if bs_mod is not None:
        clear_fn = getattr(bs_mod, "clear_beads_read_cache", None)
        if callable(clear_fn):
            clear_fn()
    vi_mod = sys.modules.get("visual_inbox")
    if vi_mod is not None:
        clear_vi = getattr(vi_mod, "clear_inbox_cache", None)
        if callable(clear_vi):
            clear_vi()
    sv_mod = sys.modules.get("saved_views")
    if sv_mod is not None:
        clear_sv = getattr(sv_mod, "clear_saved_views_cache", None)
        if callable(clear_sv):
            clear_sv()


def install_test_sandbox() -> pathlib.Path:
    """Create (once) and activate the throwaway state directory for tests."""
    global _SANDBOX_ROOT

    if _SANDBOX_ROOT is not None:
        return _SANDBOX_ROOT

    root = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-test-sandbox-")).resolve()
    atexit.register(shutil.rmtree, str(root), ignore_errors=True)

    for sub in (".wolfepack", ".claude", ".claude/projects", ".gemini", ".codex", "runs"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    # --- Environment hygiene -------------------------------------------------
    # Unconditionally scrub inherited state-path env vars on test bootstrap.
    # Gate 0 Pup sandboxing sets WOLFEPACK_PROJECTS_DIR / WOLFEDEN_GATE0_AUDIT_LOG
    # to the real host ~/.wolfepack BEFORE repointing HOME/USERPROFILE to a temp dir,
    # so Path.home() alone cannot be trusted to detect host-state overrides.
    for key in _LIVE_HOME_ENV_VARS:
        if key in os.environ:
            os.environ.pop(key, None)

    for key, rel in _SANDBOX_ONLY_ENV_VARS:
        os.environ[key] = str(root / rel)

    # Disable background Pulse auto-restart ticker, live :8085 scaling poller,
    # and real ngrok tunnel management in hermetic tests so test servers never
    # self-restart, stall on local GPU, or hijack/kill the live ngrok tunnel.
    os.environ.pop("WOLFEDEN_ALLOW_NGROK_IN_TEST", None)
    os.environ.setdefault("WOLFEDEN_DISABLE_NGROK", "1")
    os.environ.setdefault("WOLFEDEN_DISABLE_PULSE", "1")
    os.environ.setdefault("WOLFEDEN_DISABLE_SCALING_POLL", "1")
    os.environ.setdefault("WOLFEDEN_DISABLE_AGY_BOOT_SWEEP", "1")
    os.environ.setdefault("WOLFEDEN_DISABLE_AGY_HOST_SWEEP", "1")
    os.environ.setdefault("WOLFEDEN_DISABLE_BOOT_PREWARM", "1")
    os.environ.setdefault("WOLFEPACK_TEST_NO_LIVE_ENGINE_SWAP", "1")

    # --- Redirect module-level constants -------------------------------------
    loaded: dict[str, object] = {}
    for mod_name, attr_name, rel in SANDBOXED_ATTRS:
        mod = loaded.get(mod_name)
        if mod is None:
            mod = importlib.import_module(mod_name)
            loaded[mod_name] = mod
        if hasattr(mod, attr_name):
            setattr(mod, attr_name, root / rel)

    srv_mod = loaded.get("server")
    if srv_mod is not None and hasattr(srv_mod, "_AGY_USAGE_SUBPROCESS_ENABLED"):
        setattr(srv_mod, "_AGY_USAGE_SUBPROCESS_ENABLED", False)
    if srv_mod is not None and hasattr(srv_mod, "_ROUTER_PROFILES_SCAN_ENABLED"):
        setattr(srv_mod, "_ROUTER_PROFILES_SCAN_ENABLED", False)
    st_mod = loaded.get("scaling_telemetry")
    if st_mod is not None and hasattr(st_mod, "_LIVE_BASALT_POLL_ENABLED"):
        setattr(st_mod, "_LIVE_BASALT_POLL_ENABLED", False)

    reset_server_caches()

    _SANDBOX_ROOT = root
    return root


__all__ = [
    "REPO_ROOT",
    "WOLFEDEN_DIR",
    "REAL_HOME",
    "REAL_OS_HOME",
    "REAL_WOLFE_DIR",
    "REAL_CLAUDE_DIR",
    "REAL_GEMINI_DIR",
    "REAL_CODEX_DIR",
    "SANDBOXED_ATTRS",
    "is_under_live_home_state",
    "get_sandbox_root",
    "install_test_sandbox",
    "reset_server_caches",
]
