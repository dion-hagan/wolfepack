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
import re
import shutil
import sys
import tempfile
import unittest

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
    ("lan_devices", "DEFAULT_DEVICES_PATH", ".wolfepack/lan-devices.json"),
    ("lan_devices", "DEFAULT_DEVICES_AUDIT_PATH", ".wolfepack/lan-devices-audit.jsonl"),
    ("mobile_companion", "DEFAULT_NOTIFICATION_PREFS_PATH", ".wolfepack/mobile-notification-prefs.json"),
    ("quota_calibration", "DEFAULT_QUOTA_HISTORY_PATH", ".claude/wolfeden-quota-history.json"),
    ("projects", "PROJECTS_PATH", ".claude/wolfeden-projects.json"),
    ("projects", "PROJECTS_DIR", ".wolfepack/projects"),
    ("projects", "DEN_LEAD_PATH", ".wolfepack/den-lead.json"),
    ("projects", "_DEFAULT_PROJECTS_PATH", ".claude/wolfeden-projects.json"),
    ("projects", "_DEFAULT_PROJECTS_DIR", ".wolfepack/projects"),
    ("projects", "_DEFAULT_DEN_LEAD_PATH", ".wolfepack/den-lead.json"),
    ("onboarding", "ONBOARDING_STATE_PATH", ".wolfepack/onboarding-state.json"),
    ("onboarding", "_DEFAULT_ONBOARDING_STATE_PATH", ".wolfepack/onboarding-state.json"),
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
    ("hue_alerts", "DEFAULT_COOLDOWNS_PATH", ".wolfepack/local/plugins/local.hue-alerts/state/cooldowns.json"),
    ("remote_node_registry", "DEFAULT_REMOTE_NODES_PATH", ".wolfepack/remote-nodes.json"),
)

# Env vars that, when they point at live home state, must be dropped rather than
# rewritten: the modules resolve these lazily, so a leftover value would win over
# a test's own ``mock.patch.object`` on the module-level constant.
_LIVE_HOME_ENV_VARS = (
    "WOLFEPACK_RUNTIME_TOKENS_PATH",
    "WOLFEPACK_PROJECTS_DIR",
    "WOLFEPACK_DEN_LEAD_PATH",
    "WOLFEPACK_ONBOARDING_STATE_PATH",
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
    "WOLFEPACK_MOBILE_NOTIFICATION_PREFS_PATH",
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
    "WOLFEPACK_HUE_COOLDOWNS_PATH",
    "WOLFEPACK_HUE_PRESETS_PATH",
    "WOLFEPACK_REMOTE_NODES_PATH",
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
    # wp-3qi.6: update-tx Zone C state (update-tx.json / active-generation.json /
    # generations/) — keeps every test's A/B state machine off the live ~/.wolfepack.
    ("WOLFEPACK_LOCAL_DIR", ".wolfepack/local"),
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


# --------------------------------------------------------------------------
# Gate0-safe subprocess & browser helpers (wp-9be)
#
# Under a Gate0 pup sandbox, HOME/LOCALAPPDATA are redirected to temp dirs and
# ``sys.executable`` can name an interpreter path that does not exist inside
# the fence. Two systematic failures follow:
#
# 1. ``beads_store.resolve_bd_command`` runs ``.py`` fake-bd targets under
#    ``sys.executable``, so the spawn dies (WinError 2) and ``/api/beads``
#    answers ``503 bd_not_found``.
# 2. Playwright resolves its managed browser cache under ``LOCALAPPDATA``, so
#    ``BrowserType.launch()`` cannot find a Chromium binary.
#
# Every helper here is a no-op on a healthy machine (``sys.executable`` is a
# real file and the Playwright cache is reachable), so suite behaviour never
# changes there.
# --------------------------------------------------------------------------

# Windows-only extra probe roots for :func:`resolve_working_python`, as
# (base, glob) pairs. Private: unit tests in
# ``tests/test_isolation_sandbox_helpers.py`` patch it to simulate a machine
# with no other Python installed.
_WINDOWS_PYTHON_FALLBACK_GLOBS: tuple[tuple[str, str], ...] = (
    ("C:/", "Python3*/python.exe"),
    ("C:/", "Program Files/Python3*/python.exe"),
)

# Last-resort system Edge locations. Edge is Chromium-based, so Playwright can
# drive it through ``executable_path``. Patchable in unit tests.
_WINDOWS_EDGE_CANDIDATES: tuple[str, ...] = (
    "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
    "C:/Program Files/Microsoft/Edge/Application/msedge.exe",
)

# Attribute stamped on ``beads_store`` once the fake-bd python shim is
# installed, so repeated install calls never double-wrap.
_FAKE_BD_SHIM_ATTR = "_wp9be_fake_bd_python_shim"


def _is_windows_store_alias(path) -> bool:
    """True for a Microsoft Store ``WindowsApps`` python alias.

    Those aliases are 0-byte reparse points: they run only when the Store
    Python package is installed (then they work fine -- verified on the
    Gate0 dev box), and open the Store or fail otherwise. ``shutil.which``
    hands them back on PATH legitimately, so they are *last-resort*
    candidates, never first choice.
    """
    return "windowsapps" in str(path).lower()


def _latest_python_match(matches: list[pathlib.Path]) -> pathlib.Path:
    """Pick the newest ``Python3xx`` install dir out of glob matches.

    Lexicographic order is wrong across versions (``Python39`` sorts after
    ``Python312``), so compare the digit runs as integers: 312 > 39 matches
    Python 3.12 > 3.9.
    """

    def _version_key(path: pathlib.Path) -> tuple[int, ...]:
        return tuple(int(part) for part in re.findall(r"\d+", path.parent.name))

    return max(matches, key=_version_key)


def resolve_working_python() -> str:
    """Return a Python interpreter path that can actually be spawned.

    Prefers ``sys.executable`` when it is a real file (healthy machines and
    CI). Otherwise falls back, in order, to: ``python`` / ``python3`` on PATH
    (skipping the Store ``WindowsApps`` aliases), the per-user install root
    under the *real* OS profile (Gate0 redirects ``LOCALAPPDATA``, so
    ``Path.home()`` cannot be trusted), then the machine-wide ``C:\\Python3*``
    and ``C:\\Program Files\\Python3*`` roots. When nothing is found, returns
    ``sys.executable`` (or ``"python"``) so callers still get a stable value
    to report.
    """
    exe = sys.executable
    if exe and os.path.isfile(exe):
        return exe

    # Two passes: real installs first, Store ``WindowsApps`` aliases only as a
    # last resort. An alias spawns fine while the Store package is installed
    # (the common Gate0 dev-box case) and fails when it is not; either way it
    # is strictly better than the dead ``sys.executable`` this replaces.
    preferred: list[str] = []
    aliases: list[str] = []
    for name in ("python", "python3"):
        try:
            found = shutil.which(name)
        except (ValueError, OSError):
            found = None
        if not found:
            continue
        (aliases if _is_windows_store_alias(found) else preferred).append(found)

    if os.name == "nt":
        roots: list[tuple[pathlib.Path, str]] = [
            (REAL_OS_HOME / "AppData" / "Local" / "Programs" / "Python", "Python3*/python.exe")
        ]
        roots.extend(
            (pathlib.Path(root), pattern) for root, pattern in _WINDOWS_PYTHON_FALLBACK_GLOBS
        )
        for base, pattern in roots:
            try:
                matches = sorted(base.glob(pattern))
            except (OSError, ValueError):
                continue
            if matches:
                preferred.append(str(_latest_python_match(matches)))

    for candidate in (*preferred, *aliases):
        if candidate and os.path.isfile(candidate):
            return candidate
    return exe or "python"


def install_fake_bd_python_shim() -> bool:
    """Guard ``beads_store.resolve_bd_command`` against a dead ``sys.executable``.

    Under a Gate0 sandbox ``resolve_bd_command`` builds ``[sys.executable,
    <script>]`` for ``.py`` bd targets -- both the ``WOLFEPACK_BD_BIN`` env
    path and explicit sequence specs -- and every fake-bd spawn then dies with
    WinError 2, so the beads routes answer ``503 bd_not_found``.

    When (and only when) ``sys.executable`` is unusable, wraps
    ``beads_store.resolve_bd_command`` so an argv entry equal to the dead
    interpreter is swapped for :func:`resolve_working_python`. Real ``bd``
    binary resolution (a ``shutil.which("bd")`` path) and every other argv
    shape pass through untouched.

    Idempotent: returns ``False`` without touching anything on a healthy
    machine or when the shim is already installed; ``True`` when a wrapper
    was newly installed. ``install_test_sandbox()`` calls it on first install.
    """
    exe = sys.executable
    if exe and os.path.isfile(exe):
        return False  # Healthy interpreter: nothing to guard.
    working = resolve_working_python()
    if not working or not os.path.isfile(working) or working == exe:
        return False

    mod = sys.modules.get("beads_store")
    if mod is None:
        try:
            mod = importlib.import_module("beads_store")
        except Exception:
            return False
    if getattr(mod, _FAKE_BD_SHIM_ATTR, False):
        return False

    orig_resolve = mod.resolve_bd_command

    def _resolve_with_working_python(bd_bin=None, _orig=orig_resolve, _py=working):
        argv, display = _orig(bd_bin)
        if argv and argv[0] == exe:
            argv = [_py, *argv[1:]]
        return argv, display

    mod.resolve_bd_command = _resolve_with_working_python
    setattr(mod, _FAKE_BD_SHIM_ATTR, True)
    return True


def _chromium_fallback_candidates() -> list[pathlib.Path]:
    """Installed browser executables to try when Playwright's cache is unreachable.

    Search order mirrors ``tests/test_impact_confirm_ui.py::_launch_chromium``:
    ``PLAYWRIGHT_BROWSERS_PATH`` (when set), the current ``LOCALAPPDATA``
    (which may be a redirected Gate0 temp dir), then the ms-playwright cache
    under the *real* OS profile -- plus system Edge on Windows as a last
    resort. Only already-installed browsers are found; nothing is downloaded
    and no approval is bypassed.
    """
    bases: list[pathlib.Path] = []
    env_dir = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if env_dir:
        env_path = pathlib.Path(env_dir)
        bases.append(env_path if env_path.name == "ms-playwright" else env_path / "ms-playwright")
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        bases.append(pathlib.Path(local_appdata) / "ms-playwright")
    if os.name == "nt":
        bases.append(REAL_OS_HOME / "AppData" / "Local" / "ms-playwright")
    else:
        bases.append(REAL_OS_HOME / ".cache" / "ms-playwright")

    patterns = (
        "chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe",
        "chromium-*/chrome-win/chrome.exe",
        "chromium_headless_shell-*/chrome-linux/headless_shell",
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-mac/Chromium.app/Contents/MacOS/Chromium",
    )
    candidates: list[pathlib.Path] = []
    for base in bases:
        for pattern in patterns:
            try:
                candidates.extend(sorted(base.glob(pattern)))
            except (OSError, ValueError):
                continue
    if os.name == "nt":
        candidates.extend(pathlib.Path(edge) for edge in _WINDOWS_EDGE_CANDIDATES)
    return [exe for exe in candidates if exe.is_file()]


def launch_chromium_hermetic(playwright_instance, **kwargs):
    """Launch Chromium, falling back to an already-installed browser executable.

    Drop-in replacement for ``playwright_instance.chromium.launch(**kwargs)``
    for the common Gate0 failure: Playwright resolves its managed browser
    cache under ``LOCALAPPDATA``, which the sandbox redirects to an empty
    temp dir, so ``BrowserType.launch()`` raises "Executable doesn't exist".
    The standard launch is tried first; on failure each installed
    Chromium / headless-shell found by :func:`_chromium_fallback_candidates`
    is retried with ``executable_path`` (system Edge included on Windows).
    When the caller pinned ``executable_path`` themselves, the original error
    is re-raised instead of falling back. When no installed browser is found,
    raises ``unittest.SkipTest`` -- suites skip rather than fail, matching the
    ``tests/test_impact_confirm_ui.py::_launch_chromium`` contract.
    """
    first_error: Exception | None = None
    try:
        return playwright_instance.chromium.launch(**kwargs)
    except Exception as exc:  # noqa: BLE001 - any launch failure means "try the fallbacks"
        if "executable_path" in kwargs:
            raise
        first_error = exc

    seen: set[str] = set()
    for exe in _chromium_fallback_candidates():
        key = str(exe)
        if key in seen:
            continue
        seen.add(key)
        try:
            return playwright_instance.chromium.launch(executable_path=key, **kwargs)
        except Exception:  # noqa: BLE001 - try the next installed browser
            continue
    raise unittest.SkipTest(
        "no installed chromium found (Playwright cache, PLAYWRIGHT_BROWSERS_PATH, "
        "LOCALAPPDATA, the real OS profile's ms-playwright dir and system Edge "
        f"were all checked): {first_error}"
    )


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

    # wp-9be Gate0 guard: the redirect loop above imports ``server``, which
    # imports ``beads_store``; if ``sys.executable`` names a dead path (sandboxed
    # HOME/LOCALAPPDATA), fake-bd ``.py`` spawns would die with WinError 2 and
    # /api/beads would answer 503 bd_not_found. No-op on healthy machines.
    install_fake_bd_python_shim()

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
    "resolve_working_python",
    "install_fake_bd_python_shim",
    "launch_chromium_hermetic",
]
