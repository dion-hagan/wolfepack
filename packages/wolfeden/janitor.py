#!/usr/bin/env python3
"""Safe janitor cron agent for WolfeDen (wp-63t).

Bounded, auditable hygiene passes over stale threads, dead surfaces, orphaned
artifacts, stale bead links and merged worktrees. Runs on the ``builtin-janitor``
cron schedule or on demand from the UI.

Safety model
------------
- Dry-run by default (``dry_run_default``); nothing changes on disk until that
  is explicitly turned off.
- Every tick is bounded by ``max_items_per_tick`` via a :class:`TickBudget`;
  work past the budget is recorded as ``budget_exhausted`` skips.
- A :class:`SafetyContext` collects every guardrail reason (active threads,
  live PIDs, warm sessions, pinned / manual-unarchived threads, lead-alpha and
  den-lead seats, threads linked to open beads, bound worktree CWDs) so the
  janitor never archives, prunes or removes anything a session still needs.
- Destructive file work is fenced: protected names are never touched, every
  unlink is verified to sit inside its root, ``.beads/`` is never written, and
  ``git worktree remove`` is never run with ``--force``.
- Every tick appends one JSONL audit line (append-only, never truncated) and
  keeps the last run in memory for the status endpoint.

Stdlib-only. Never reads ``.env`` or credential files.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable, Iterator

# --- safe import of the sibling scheduler module ------------------------------
# janitor.py lives next to scheduler.py inside packages/wolfeden/. Depending on
# how the server imports the package, either a flat ``import scheduler`` or a
# package-relative import works. Both are optional: if the module is unavailable
# we fall back to a minimal built-in cron validator so config handling works.
_scheduler = None
try:  # pragma: no cover - import shape depends on the host
    import scheduler as _scheduler  # type: ignore
except ImportError:  # pragma: no cover
    try:
        from . import scheduler as _scheduler  # type: ignore
    except ImportError:
        _scheduler = None

parse_cron: Callable[[str], Any] | None = getattr(_scheduler, "parse_cron", None)
CRON_ALIASES: dict[str, str] = dict(getattr(_scheduler, "CRON_ALIASES", {}) or {})

# Optional sibling beads_store import used only as a read-only fallback by the
# initiatives audit phase when no ``list_beads_for_project`` adapter is supplied.
_beads_store = None
try:  # pragma: no cover - import shape depends on the host
    import beads_store as _beads_store  # type: ignore
except ImportError:  # pragma: no cover
    try:
        from . import beads_store as _beads_store  # type: ignore
    except ImportError:
        _beads_store = None

# Optional sibling projects import used only by the leaked-project sweeper
# (wp-4y0.31) to detect temp/test cwds via ``is_temp_or_test_cwd``. Both import
# shapes are optional; when the module is unavailable the phase falls back to a
# minimal built-in detector so the sweeper keeps working.
_projects_mod = None
try:  # pragma: no cover - import shape depends on the host
    import projects as _projects_mod  # type: ignore
except ImportError:  # pragma: no cover
    try:
        from . import projects as _projects_mod  # type: ignore
    except ImportError:
        _projects_mod = None

_TEMP_CWD_SEGMENTS_FALLBACK = frozenset({"temp", "creatortemp"})
_TEMP_TMP_SEGMENT_RE_FALLBACK = re.compile(r"^tmp[a-z0-9_]{6,}$")


def _is_temp_or_test_cwd(cwd) -> bool:
    """Temp/test cwd detection; delegates to ``projects.is_temp_or_test_cwd``.

    Resolves the delegate on every call so test sandboxes that patch the
    sibling module still work, and falls back to a minimal built-in detector
    (Windows ``Temp``/``CreatorTemp``, POSIX ``/tmp``/``/var/folders``,
    ``pytest-of-*``, ``bgtasks-restart-*`` and ``tmpXXXXXX`` segments).
    """
    checker = getattr(_projects_mod, "is_temp_or_test_cwd", None)
    if checker is not None:
        try:
            return bool(checker(cwd))
        except Exception:  # pragma: no cover - defensive
            pass
    text = str(cwd or "").strip()
    if not text:
        return False
    lowered = text.replace("\\", "/").lower()
    if lowered.startswith("/tmp/") or lowered == "/tmp":
        return True
    if "/var/folders/" in lowered:
        return True
    for part in re.split(r"[/\\]", text):
        low = part.strip().lower()
        if not low:
            continue
        if low in _TEMP_CWD_SEGMENTS_FALLBACK:
            return True
        if low.startswith(("pytest-of-", "bgtasks-restart-")):
            return True
        if _TEMP_TMP_SEGMENT_RE_FALLBACK.match(low):
            return True
    return False

DEFAULT_JANITOR_CONFIG_PATH = pathlib.Path.home() / ".claude" / "wolfeden-janitor.json"
DEFAULT_JANITOR_AUDIT_PATH = pathlib.Path.home() / ".claude" / "wolfeden-janitor-audit.jsonl"
# Internal bookkeeping sibling (worktree scan cursors), written next to the
# janitor config / audit files (wp-4y0.37). Protected so no sweep can delete it.
JANITOR_STATE_FILENAME = "wolfeden-janitor-state.json"
JANITOR_SCHEDULE_ID = "builtin-janitor"
MAX_INITIATIVE_AUDIT_SAMPLES = 25
_ORPHAN_CHECK_STATUSES = frozenset({"open", "in_progress", "blocked"})


def default_janitor_config_path() -> pathlib.Path:
    """Janitor config path, overridable via ``WOLFEPACK_JANITOR_CONFIG_FILE``."""
    env = os.environ.get("WOLFEPACK_JANITOR_CONFIG_FILE", "").strip()
    if env:
        return pathlib.Path(env)
    return DEFAULT_JANITOR_CONFIG_PATH


def default_janitor_audit_path() -> pathlib.Path:
    """Audit log path, overridable via ``WOLFEPACK_JANITOR_AUDIT_FILE``."""
    env = os.environ.get("WOLFEPACK_JANITOR_AUDIT_FILE", "").strip()
    if env:
        return pathlib.Path(env)
    return DEFAULT_JANITOR_AUDIT_PATH


# --- config --------------------------------------------------------------------

DEFAULT_JANITOR_CONFIG: dict[str, Any] = {
    "enabled": False,
    "cron": "15 */6 * * *",
    "dry_run_default": True,
    "min_idle_hours": 24.0,
    "min_closed_bead_days": 14.0,
    "min_surface_age_hours": 24.0,
    "min_artifact_age_hours": 24.0,
    "min_worktree_age_hours": 24.0,
    "max_items_per_tick": 50,
    "max_worktrees_per_tick": 50,
    "phase_budget_s": 10.0,
    "prune_merged_worktrees": False,
    "prune_non_user_projects": True,
    # Alpha self-PFP avatar cache hygiene (wp-4y0.76): prune orphaned handle
    # files and crash-leftover temp renders from the avatars directory.
    "prune_orphan_avatars": True,
    "min_avatar_tmp_age_hours": 1.0,
}

_BOOL_KEYS = (
    "enabled",
    "dry_run_default",
    "prune_merged_worktrees",
    "prune_non_user_projects",
    "prune_orphan_avatars",
)
_FLOAT_HOUR_KEYS = (
    "min_idle_hours",
    "min_surface_age_hours",
    "min_artifact_age_hours",
    "min_worktree_age_hours",
    "min_avatar_tmp_age_hours",
)
_MAX_HOURS = 8760.0
_MAX_BEAD_DAYS = 3650.0
_MIN_ITEMS = 1
_MAX_ITEMS = 500
_MIN_WORKTREES = 1
_MAX_WORKTREES = 1000
_MIN_PHASE_BUDGET_S = 0.1
_MAX_PHASE_BUDGET_S = 120.0

_CRON_FIELD_RE = re.compile(r"^(\*|\d+)(-\d+)?(/\d+)?$")


def _is_finite(value: float) -> bool:
    return value == value and value not in (float("inf"), float("-inf"))


def _fallback_parse_cron(expr: str) -> None:
    """Minimal 5-field cron shape check, used only when scheduler is absent."""
    parts = expr.split()
    if len(parts) != 5:
        raise ValueError(f"cron must have 5 fields: {expr!r}")
    for part in parts:
        for seg in part.split(","):
            if not _CRON_FIELD_RE.match(seg):
                raise ValueError(f"invalid cron field {part!r} in {expr!r}")


def _validate_cron(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("cron must be a string")
    raw = value.strip()
    if not raw:
        raise ValueError("cron must be a non-empty string")
    expanded = CRON_ALIASES.get(raw, raw)
    if parse_cron is not None:
        try:
            result = parse_cron(expanded)
        except Exception as exc:
            raise ValueError(f"invalid cron expression {value!r}: {exc}") from exc
        if result is None:
            raise ValueError(f"invalid cron expression {value!r}")
    else:
        _fallback_parse_cron(expanded)
    return expanded


def _validate_bool(value: Any, key: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


def _validate_float_range(value: Any, key: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{key} must be a number")
    num = float(value)
    if not _is_finite(num):
        raise ValueError(f"{key} must be a finite number")
    if not (lo <= num <= hi):
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return num


def _validate_int_range(value: Any, key: str, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{key} must be an integer")
    if isinstance(value, int):
        num = value
    elif isinstance(value, float) and value.is_integer():
        num = int(value)
    else:
        raise ValueError(f"{key} must be an integer")
    if not (lo <= num <= hi):
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return num


def validate_config_patch(patch: Any) -> dict[str, Any]:
    """Validate a user-supplied config patch; returns cleaned known keys only.

    Raises ``ValueError`` for unknown keys or malformed values.
    """
    if not isinstance(patch, dict):
        raise ValueError("config patch must be a dict")
    unknown = [str(k) for k in patch if k not in DEFAULT_JANITOR_CONFIG]
    if unknown:
        raise ValueError(f"unknown config keys: {', '.join(sorted(unknown))}")
    out: dict[str, Any] = {}
    for key in _BOOL_KEYS:
        if key in patch:
            out[key] = _validate_bool(patch[key], key)
    if "cron" in patch:
        out["cron"] = _validate_cron(patch["cron"])
    for key in _FLOAT_HOUR_KEYS:
        if key in patch:
            out[key] = _validate_float_range(patch[key], key, 0.0, _MAX_HOURS)
    if "min_closed_bead_days" in patch:
        out["min_closed_bead_days"] = _validate_float_range(
            patch["min_closed_bead_days"], "min_closed_bead_days", 0.0, _MAX_BEAD_DAYS
        )
    if "max_items_per_tick" in patch:
        out["max_items_per_tick"] = _validate_int_range(
            patch["max_items_per_tick"], "max_items_per_tick", _MIN_ITEMS, _MAX_ITEMS
        )
    if "max_worktrees_per_tick" in patch:
        out["max_worktrees_per_tick"] = _validate_int_range(
            patch["max_worktrees_per_tick"], "max_worktrees_per_tick", _MIN_WORKTREES, _MAX_WORKTREES
        )
    if "phase_budget_s" in patch:
        out["phase_budget_s"] = _validate_float_range(
            patch["phase_budget_s"], "phase_budget_s", _MIN_PHASE_BUDGET_S, _MAX_PHASE_BUDGET_S
        )
    return out


def normalize_config(raw: Any) -> dict[str, Any]:
    """Merge ``raw`` over the defaults, falling back per-key on invalid values."""
    cfg = dict(DEFAULT_JANITOR_CONFIG)
    if not isinstance(raw, dict):
        return cfg
    for key in _BOOL_KEYS:
        try:
            if key in raw:
                cfg[key] = _validate_bool(raw[key], key)
        except ValueError:
            pass
    try:
        if raw.get("cron") is not None:
            cfg["cron"] = _validate_cron(raw["cron"])
    except ValueError:
        pass
    for key in _FLOAT_HOUR_KEYS:
        try:
            if key in raw:
                cfg[key] = _validate_float_range(raw[key], key, 0.0, _MAX_HOURS)
        except ValueError:
            pass
    try:
        if "min_closed_bead_days" in raw:
            cfg["min_closed_bead_days"] = _validate_float_range(
                raw["min_closed_bead_days"], "min_closed_bead_days", 0.0, _MAX_BEAD_DAYS
            )
    except ValueError:
        pass
    try:
        if "max_items_per_tick" in raw:
            cfg["max_items_per_tick"] = _validate_int_range(
                raw["max_items_per_tick"], "max_items_per_tick", _MIN_ITEMS, _MAX_ITEMS
            )
    except ValueError:
        pass
    try:
        if "max_worktrees_per_tick" in raw:
            cfg["max_worktrees_per_tick"] = _validate_int_range(
                raw["max_worktrees_per_tick"], "max_worktrees_per_tick", _MIN_WORKTREES, _MAX_WORKTREES
            )
    except ValueError:
        pass
    try:
        if "phase_budget_s" in raw:
            cfg["phase_budget_s"] = _validate_float_range(
                raw["phase_budget_s"], "phase_budget_s", _MIN_PHASE_BUDGET_S, _MAX_PHASE_BUDGET_S
            )
    except ValueError:
        pass
    return cfg


# --- scheduler integration -------------------------------------------------------

def ensure_janitor_schedule(sched: Any, config: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Ensure the built-in janitor schedule exists on ``sched``."""
    if sched is None:
        return None
    cfg = normalize_config(config) if config is not None else dict(DEFAULT_JANITOR_CONFIG)
    ensure = getattr(sched, "ensure_builtin_schedule", None)
    if not callable(ensure):
        return None
    return ensure(
        JANITOR_SCHEDULE_ID,
        {
            "name": "Safe Janitor Hygiene",
            "cron": cfg["cron"],
            "enabled": bool(cfg["enabled"]),
            "action_type": "janitor",
            "trigger_on": "always",
            "check_cmd": "",
            "builtin": True,
        },
    )


def sync_janitor_schedule(sched: Any, config: dict[str, Any]) -> dict[str, Any] | None:
    """Create-if-needed, then align the built-in schedule with ``config``."""
    if sched is None:
        return None
    cfg = normalize_config(config)
    ensure_janitor_schedule(sched, cfg)
    update = getattr(sched, "update_schedule", None)
    if callable(update):
        return update(JANITOR_SCHEDULE_ID, {"enabled": bool(cfg["enabled"]), "cron": str(cfg["cron"])})
    return None


# --- path & safety helpers --------------------------------------------------------

PROTECTED_FILENAMES = frozenset({
    "user.md",
    "memory.md",
    "claude.md",
    "agents.md",
    ".env",
    "inbox.json",
    "bridge-log.jsonl",
    "wolfeden.json",
    "wolfeden-projects.json",
    "wolfeden-alphas.json",
    "wolfeden-profiles.json",
    "wolfeden-schedules.json",
    "wolfeden-janitor.json",
    "wolfeden-janitor-audit.jsonl",
    JANITOR_STATE_FILENAME,
    "settings.json",
    "auth.json",
    "runtime-tokens.json",
    "wolfeden-councils.json",
    "wolfeden-tasks.json",
    # Bead attachments sidecar (wp-ew5.1): the per-project manifest index and the
    # durable snapshot directory. Both outlive the worktree they were attached from,
    # so the janitor must never sweep them as stale project artifacts.
    "beads-attachments.json",
    # Alpha self-PFP avatars (wp-l4a.3): the opt-in toggle and the durable
    # ``~/.wolfepack/avatars/<handle>.webp`` cache with its ``.meta.json`` prompt
    # sidecars. Regenerating an avatar costs a Nano Banana render, so a sweep must
    # never prune them as stale state.
    "avatar-config.json",
})
PROTECTED_DIR_NAMES = frozenset({".beads", ".git", "skills", "beads-attachments", "avatars"})


def is_protected_path(path: pathlib.Path | str) -> bool:
    """True when ``path`` names a file or directory the janitor must never touch."""
    try:
        p = path if isinstance(path, pathlib.Path) else pathlib.Path(str(path))
    except (TypeError, ValueError):
        return True
    name = p.name.lower()
    if name in PROTECTED_FILENAMES:
        return True
    if name.startswith(".env."):
        return True
    for part in p.parts:
        if part.lower() in PROTECTED_DIR_NAMES:
            return True
    return False


def _is_within_root(path: pathlib.Path, root: pathlib.Path) -> bool:
    """True when ``path`` resolves to ``root`` or inside it."""
    try:
        resolved = pathlib.Path(path).resolve()
        root_resolved = pathlib.Path(root).resolve()
    except (OSError, ValueError):
        return False
    return resolved == root_resolved or root_resolved in resolved.parents


def _norm_cwd_key(raw: Any) -> str:
    """Case-insensitive, resolved key for comparing CWDs across platforms."""
    if raw is None:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    try:
        resolved = pathlib.Path(text).resolve()
    except (OSError, ValueError):
        resolved = pathlib.Path(text)
    try:
        return os.path.normcase(os.path.normpath(str(resolved)))
    except (OSError, ValueError):
        return text.lower()


def _parse_ts_epoch(raw: Any) -> float | None:
    """Parse an ISO-8601 string (``Z`` or offset) or numeric epoch to a float."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except (OverflowError, ValueError):
            return None
        return val if _is_finite(val) else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
        if _is_finite(val):
            return val
    except ValueError:
        pass
    iso = text
    if iso.endswith("Z") or iso.endswith("z"):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    try:
        return dt.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def _utc_now_iso(ts: float | None = None) -> str:
    if ts is None:
        ts = time.time()
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_json_file(path: pathlib.Path) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _atomic_write_json(path: pathlib.Path, data: Any) -> bool:
    """Write JSON atomically; the temp name matches the artifact cleaner pattern."""
    tmp: pathlib.Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False, default=str)
            fh.write("\n")
        os.replace(tmp, path)
        return True
    except (OSError, ValueError):
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
        return False


def _is_atomic_temp_name(name: str) -> bool:
    """Dotfile temp names: ``.foo.tmp`` or ``.foo.tmp.<pid>.<tid>`` variants."""
    if not name.startswith(".") or len(name) < 2:
        return False
    return name.endswith(".tmp") or ".tmp." in name


def _iter_files_depth(root: pathlib.Path, depth: int) -> Iterator[pathlib.Path]:
    """Yield files at the top of ``root`` plus one level into subdirectories."""
    try:
        entries = sorted(root.iterdir())
    except (OSError, ValueError):
        return
    for entry in entries:
        if is_protected_path(entry):
            continue
        try:
            if entry.is_file():
                yield entry
            elif depth > 0 and entry.is_dir():
                for sub in sorted(entry.iterdir()):
                    if is_protected_path(sub):
                        continue
                    if sub.is_file():
                        yield sub
        except OSError:
            continue


# --- session helpers -----------------------------------------------------------------

def _session_role(sess: dict) -> str:
    for key in ("role", "tier", "type", "kind", "agent_type", "thread_type"):
        val = sess.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return ""


def _role_is_pup_or_reviewer(role: str) -> bool:
    return ("pup" in role) or ("reviewer" in role)


# Titles of persistent named Beta leads follow "<Name> · <Team>" or "<Name> • <Team>"
# (aligned with server.py's _MANAGER_PATTERN_RE, supporting Unicode names and any team casing).
_NAMED_BETA_SEPS = "[" + re.escape(chr(0x00B7)) + re.escape(chr(0x2022)) + "]"
_NAMED_BETA_TITLE_RE = re.compile(
    r"^(?:start\s+)?(?:[^\w\s]+\s*)?([^\W\d_][\w-]{1,24})\s*"
    + _NAMED_BETA_SEPS
    + r"\s*([^(\n]{2,48})",
    re.UNICODE,
)
_NON_NAMED_BETA_WORDS = frozenset({
    "pr", "review", "task", "step", "run", "session", "thread", "claude",
    "test", "build", "fix", "brief", "note", "update", "start",
    "this", "that", "here", "there", "all", "new",
})


def _is_superseded_rotated(sess: dict) -> bool:
    """True when this thread was rotated into a newer shift (``rotated_to`` set)."""
    return bool(str(sess.get("rotated_to") or "").strip())


def _is_named_beta(sess: dict) -> bool:
    """True for persistent named Beta leads (explicit flag or "<Name> · <Team>" title)."""
    if sess.get("is_named_beta") or sess.get("named") or sess.get("persistent"):
        return True
    for key in ("custom_title", "display_title", "title", "label"):
        text = str(sess.get(key) or "").strip()
        if not text:
            continue
        m = _NAMED_BETA_TITLE_RE.match(text)
        if m and m.group(1).lower() not in _NON_NAMED_BETA_WORDS:
            return True
    return False


def _cwd_is_worktree_path(raw: Any, project_root_cwds: set[str] | None = None) -> bool:
    """True when ``raw`` looks like a git worktree path rather than a project root.

    A cwd that is a known project root is never a worktree, whatever its shape.
    """
    text = str(raw or "").strip()
    if not text:
        return False
    if project_root_cwds and _norm_cwd_key(text) in project_root_cwds:
        return False
    try:
        parts = list(pathlib.Path(text).parts)
    except (TypeError, ValueError):
        parts = text.replace("\\", "/").split("/")
    for part in parts:
        low = part.lower()
        if low in ("worktrees", ".worktrees", "wt"):
            return True
        if low.endswith("-wt") or low.endswith("_wt"):
            return True
    return False


def _is_adhoc_worktree_beta(sess: dict, project_root_cwds: set[str] | None = None) -> bool:
    """True for ad-hoc (non-named) Beta sessions tied to a worktree cwd.

    Live unrotated named Betas are never ad-hoc: they stay idle for ``/clear``
    reuse instead of being archived.
    """
    if _session_role(sess) != "beta":
        return False
    if bool(sess.get("ad_hoc")) or bool(sess.get("ephemeral")):
        return True
    if _is_named_beta(sess):
        return False
    if str(sess.get("worktree") or sess.get("worktree_path") or "").strip():
        return True
    cwd = sess.get("cwd") or sess.get("root_cwd")
    if cwd and _cwd_is_worktree_path(cwd, project_root_cwds):
        return True
    return False


def _domain_alpha_seat_ids(item: Any) -> set[str]:
    """Thread ids of the Domain-Alpha seats registered on a project/pack record.

    ``domain_alphas`` entries are normally dicts with a ``thread_id``; a bare
    string entry is accepted as the id itself. Used by the safety context so a
    registered Domain Alpha counts as a live seat (wp-4y0.61).
    """
    ids: set[str] = set()
    if not isinstance(item, dict):
        return ids
    for entry in item.get("domain_alphas") or ():
        if isinstance(entry, dict):
            tid = str(entry.get("thread_id") or "").strip()
        else:
            tid = str(entry or "").strip()
        if tid:
            ids.add(tid)
    return ids


def _session_id_forms(sess: dict) -> list[str]:
    """Every identifier form a session can be addressed by."""
    forms: list[str] = []

    def add(val: Any) -> None:
        text = str(val or "").strip()
        if text and text not in forms:
            forms.append(text)

    add(sess.get("id"))
    for alias in sess.get("alias_ids") or []:
        add(alias)
    for key in ("claude_session_id", "claude_id", "session_id"):
        val = sess.get(key)
        if val:
            add(f"claude:{val}")
    for key in ("agy_conversation_id", "antigravity_conversation_id", "agy_id"):
        val = sess.get(key)
        if val:
            add(f"antigravity:{val}")
    return forms


def _parent_thread_is_dead(
    sess: dict,
    sessions_by_id: dict[str, dict],
    archived_ids: set[str],
    safety: SafetyContext,
) -> bool:
    """True when a session's parent lead seat is gone (wp-4y0.61).

    Dead means: no parent recorded, the parent thread is unknown, the parent is
    archived, the parent was superseded (rotated into a newer shift), or the
    parent is terminal and no longer a configured live seat. A parent that is
    merely idle, blocked, or still a live seat keeps its children protected.
    """
    pid = str(sess.get("parent_id") or sess.get("parent_session_id") or "").strip()
    if not pid:
        return True
    candidates = [pid]
    if ":" not in pid:
        candidates.append("harness:%s" % pid)
    parent = None
    for cand in candidates:
        if cand in sessions_by_id:
            parent = sessions_by_id[cand]
            break
    if parent is None:
        return True
    parent_forms = _session_id_forms(parent)
    if bool(parent.get("archived")) or any(f in archived_ids for f in parent_forms):
        return True
    if _is_superseded_rotated(parent):
        return True
    p_status = str(parent.get("status") or "").strip().lower()
    p_live = any(f in safety.live_seat_ids for f in parent_forms)
    if p_status in TERMINAL_THREAD_STATUSES and not p_live:
        return True
    return False


def _session_last_activity(sess: dict) -> float | None:
    """Newest parseable activity timestamp on a session record, if any."""
    newest: float | None = None
    for key in (
        "last_activity",
        "last_activity_ts",
        "last_activity_iso",
        "last_message_at",
        "updated_at",
        "finished_at",
        "ended_at",
        "rotated_at",
        "created_at",
    ):
        val = _parse_ts_epoch(sess.get(key))
        if val is not None and (newest is None or val > newest):
            newest = val
    return newest


def _harness_run_id(sess: dict, sid: str) -> str | None:
    for key in ("run_id", "harness_run_id"):
        val = sess.get(key)
        if val:
            return str(val).strip()
    for prefix in ("harness:", "harness-", "harness_"):
        if sid.startswith(prefix):
            rest = sid[len(prefix):].strip()
            if rest:
                return rest
    return None


def _extract_projects(state: Any) -> list[tuple[str, dict]]:
    """Normalize loaded project state into ``(project_id, record)`` pairs."""
    if isinstance(state, dict) and isinstance(state.get("projects"), (dict, list)):
        state = state["projects"]
    out: list[tuple[str, dict]] = []
    if isinstance(state, dict):
        for pid, rec in state.items():
            if isinstance(rec, dict):
                out.append((str(pid), rec))
    elif isinstance(state, list):
        for rec in state:
            if isinstance(rec, dict):
                out.append((str(rec.get("id") or rec.get("project_id") or ""), rec))
    return out


def _project_seat_handles(prec: dict) -> set[str]:
    """Every Alpha handle bound to one project record (wp-4y0.76 review).

    Covers the top-level lead/alpha seats plus every Pack's lead/alpha/default
    handle and its Domain-Alpha seats, so a pack or domain Alpha is never
    classified as an orphan just because it holds no top-level seat.
    """
    found: set[str] = set()

    def _add(value: Any) -> None:
        text = str(value or "").strip().lower()
        if text:
            found.add(text)

    def _add_seats(seats: Any) -> None:
        for seat in seats if isinstance(seats, (list, tuple)) else ():
            if isinstance(seat, dict):
                _add(seat.get("handle"))

    _add(prec.get("lead_alpha_handle"))
    _add(prec.get("alpha_handle"))
    _add_seats(prec.get("domain_alphas"))
    packs = prec.get("packs")
    for pack in packs if isinstance(packs, (list, tuple)) else ():
        if not isinstance(pack, dict):
            continue
        _add(pack.get("lead_alpha_handle"))
        _add(pack.get("alpha_handle"))
        _add(pack.get("default_alpha"))
        _add_seats(pack.get("domain_alphas"))
    return found


def _iter_surface_records(data: Any, _depth: int = 0) -> Iterator[tuple[str, dict]]:
    """Yield ``(record_id, record)`` for council/task records in a JSON surface."""
    if _depth > 3:
        return
    if isinstance(data, list):
        for rec in data:
            if isinstance(rec, dict):
                rid = str(rec.get("id") or rec.get("task_id") or rec.get("council_id") or "").strip()
                yield (rid, rec)
    elif isinstance(data, dict):
        for outer in ("councils", "tasks", "items"):
            inner = data.get(outer)
            if isinstance(inner, (dict, list)):
                yield from _iter_surface_records(inner, _depth + 1)
                return
        for key, rec in data.items():
            if isinstance(rec, dict):
                yield (str(key), rec)


def _record_age_ts(rec: dict) -> float | None:
    """Newest parseable timestamp on a surface record (for age checks)."""
    newest: float | None = None
    for key in ("updated_at", "closed_at", "finished_at", "archived_at", "created_at"):
        val = _parse_ts_epoch(rec.get(key))
        if val is not None and (newest is None or val > newest):
            newest = val
    return newest


# --- budget, statuses, guardrail registry ----------------------------------------------

ACTIVE_THREAD_STATUSES = frozenset({"running", "queued", "starting", "pending", "waiting_approval"})
TERMINAL_THREAD_STATUSES = frozenset({
    "done",
    "failed",
    "error",
    "stopped",
    "partial",
    "killed",
    "cancelled",
    "canceled",
})

# wp-4y0.61: idle floors for the two "stale but not obviously dead" categories.
# A blocked pup/reviewer/cron worker is only archived after at least this long
# idle (escalation may still revive it), and a finished Beta whose lead seat is
# gone is only archived after at least this long, so fresh work is never pruned.
STALE_BLOCKED_PUP_MIN_IDLE_HOURS = 24.0
STALE_ORPHANED_BETA_MIN_IDLE_HOURS = 48.0

_REASON_PRIORITY: dict[str, int] = {
    "active_thread": 6,
    "live_process": 6,
    "warm_session": 6,
    "den_lead": 6,
    "lead_alpha": 6,
    "unread_inbox_lead": 5,
    "harness_provider_active": 5,
    "linked_open_bead": 4,
    "bead_status_unknown": 4,
    "pinned": 3,
    "manual_unarchived": 3,
    "idle_session": 2,
    "archived_session": 0,
}


def _reason_priority(reason: str) -> int:
    return _REASON_PRIORITY.get(reason, 2)


class TickBudget:
    """Bounds how many mutating actions a single janitor tick may perform."""

    def __init__(self, limit: int) -> None:
        try:
            self.limit = max(0, int(limit))
        except (TypeError, ValueError):
            self.limit = 0
        self.used = 0
        self.truncated = False

    def try_consume(self) -> bool:
        if self.used < self.limit:
            self.used += 1
            return True
        self.truncated = True
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "limit": self.limit,
            "used": self.used,
            "remaining": max(0, self.limit - self.used),
            "truncated": self.truncated,
        }


class SafetyContext:
    """Guardrail registry built once per tick, consulted by every phase."""

    def __init__(self, now_ts: float) -> None:
        self.now_ts = now_ts
        self.reasons: dict[str, str] = {}
        self.active_thread_ids: set[str] = set()
        self.protected_thread_ids: set[str] = set()
        self.live_seat_ids: set[str] = set()
        self.bound_cwds: set[str] = set()
        self.projects_with_unread_inbox: set[str] = set()
        self.beads_by_project: dict[str, dict[str, dict[str, Any]] | None] = {}

    def protect(self, tid: str, reason: str, *, active: bool = False) -> None:
        text = str(tid or "").strip()
        if not text:
            return
        self.protected_thread_ids.add(text)
        if active:
            self.active_thread_ids.add(text)
        prev = self.reasons.get(text)
        if prev is None or _reason_priority(reason) > _reason_priority(prev):
            self.reasons[text] = reason

    def protect_session(self, sess: dict, reason: str, *, active: bool = False) -> None:
        if not isinstance(sess, dict):
            return
        for form in _session_id_forms(sess):
            self.protect(form, reason, active=active)

    def protect_reason(self, tid: str) -> str | None:
        return self.reasons.get(str(tid or "").strip())

    def bind_cwd(self, raw: Any) -> None:
        key = _norm_cwd_key(raw)
        if key:
            self.bound_cwds.add(key)


# --- the service ------------------------------------------------------------------------

class _Tick:
    """Mutable state shared by the janitor phases of one tick."""

    def __init__(
        self,
        *,
        run_id: str,
        cfg: dict[str, Any],
        trigger: str,
        dry_run: bool,
        now: float,
        budget: TickBudget,
        safety: SafetyContext,
    ) -> None:
        self.run_id = run_id
        self.cfg = cfg
        self.trigger = trigger
        self.dry_run = dry_run
        self.now = now
        self.budget = budget
        self.safety = safety
        self.sessions: list[dict[str, Any]] = []
        self.actions: list[dict[str, Any]] = []
        self.skipped: list[dict[str, Any]] = []
        self.worktrees_report: list[dict[str, Any]] = []
        self.worktrees_stats: dict[str, Any] = {
            "total_worktrees": 0,
            "inspected_count": 0,
            "skipped_fast_count": 0,
            "prunable_count": 0,
            "truncated": False,
            "truncated_reason": None,
            "cursor_start": None,
            "cursor_next": None,
        }
        self.initiatives_report: dict[str, Any] = {
            "checked_projects": 0,
            "skipped_projects": 0,
            "orphaned_beads_count": 0,
            "drifted_initiatives_count": 0,
            "orphaned_beads": [],
            "drifted_initiatives": [],
            "samples_truncated": False,
            "read_only": True,
        }
        self.agy_orphan_reaper_report: dict[str, Any] = {
            "ok": True,
            "dry_run": dry_run,
            "scanned": 0,
            "orphans_found": 0,
            "orphans_reaped": 0,
            "skipped_live_parent": 0,
            "skipped_too_young": 0,
            "skipped_protected": 0,
            "reclaimed_mb": 0.0,
            "reaped_pids": [],
            "errors": [],
        }
        self.leaked_projects_report: dict[str, Any] = {
            "enabled": True,
            "dry_run": dry_run,
            "checked": 0,
            "pruned": 0,
            "would_prune": 0,
            "skipped_protected": 0,
            "truncated": False,
            "truncated_reason": None,
            "errors": [],
        }
        # Alpha avatar cache sweep (wp-4y0.76). ``orphan_avatars_found`` /
        # ``orphan_avatars_deleted`` / ``stale_avatar_temps_deleted`` / ``items``
        # are the bead contract; the remaining counters break the totals down by
        # category (orphan handle files, dangling sidecars, stale temps).
        self.orphan_avatars_report: dict[str, Any] = {
            "enabled": True,
            "dry_run": dry_run,
            "scanned": 0,
            "roster_resolved": False,
            "active_handles": [],
            "orphan_avatars_found": 0,
            "orphan_avatars_deleted": 0,
            "orphan_avatars_would_delete": 0,
            "dangling_meta_found": 0,
            "dangling_meta_deleted": 0,
            "dangling_meta_would_delete": 0,
            "stale_avatar_temps_found": 0,
            "stale_avatar_temps_deleted": 0,
            "stale_avatar_temps_would_delete": 0,
            "skipped_symlinks": 0,
            "errors": [],
            "truncated": False,
            "truncated_reason": None,
            "items": [],
        }


class JanitorService:
    """Bounded janitor passes over WolfeDen state, with dry-run and audit."""

    def __init__(
        self,
        *,
        config_path: pathlib.Path | str | None = None,
        audit_path: pathlib.Path | str | None = None,
        adapters: dict[str, Any] | None = None,
    ) -> None:
        self._config_path_override = pathlib.Path(config_path) if config_path else None
        self._audit_path_override = pathlib.Path(audit_path) if audit_path else None
        self._adapters: dict[str, Any] = dict(adapters) if isinstance(adapters, dict) else {}
        self._run_lock = threading.Lock()
        self._last_run: dict[str, Any] | None = None
        self._active_run_id: str | None = None
        self._active_dry_run: bool | None = None

    # -- paths & adapters ----------------------------------------------------------

    def _config_path(self) -> pathlib.Path:
        return self._config_path_override or default_janitor_config_path()

    def _audit_path(self) -> pathlib.Path:
        return self._audit_path_override or default_janitor_audit_path()

    def _state_path(self) -> pathlib.Path:
        """Sibling state file for janitor-internal bookkeeping (wp-4y0.37).

        Lives next to the config / audit files: the ``config_dir`` adapter when
        the host supplies one, otherwise the janitor config's own directory.
        """
        config_dir = self._safe_call(self._adapter("config_dir"), None)
        if config_dir is not None:
            try:
                return pathlib.Path(str(config_dir)) / JANITOR_STATE_FILENAME
            except (TypeError, ValueError):
                pass
        return self._config_path().with_name(JANITOR_STATE_FILENAME)

    def _adapter(self, name: str) -> Callable[..., Any] | None:
        fn = self._adapters.get(name)
        return fn if callable(fn) else None

    def _safe_call(self, fn: Callable[..., Any] | None, default: Any, *args: Any, **kwargs: Any) -> Any:
        if fn is None:
            return default
        try:
            return fn(*args, **kwargs)
        except Exception:
            return default

    def _get_scheduler(self) -> Any:
        return self._safe_call(self._adapter("get_scheduler"), None)

    def _git(self, args: list[str], cwd: pathlib.Path, timeout: float = 15) -> subprocess.CompletedProcess | None:
        """Run git via the adapter hook, or a plain subprocess default."""
        fn = self._adapter("git_runner")
        if fn is not None:
            try:
                return fn(list(args), cwd, timeout)
            except Exception:
                return None
        kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "capture_output": True,
            "text": True,
            "timeout": timeout,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            return subprocess.run(["git", *args], **kwargs)
        except Exception:
            return None

    def _id_on_disk(self, tid: str, runs_dirs: Any) -> bool:
        """True when a thread id still has a directory in any runs dir."""
        text = str(tid or "").strip()
        if not text:
            return False
        try:
            variants = {text, text.replace(":", "_"), text.replace(":", "-")}
        except (TypeError, ValueError):
            return False
        if not isinstance(runs_dirs, (list, tuple)):
            return False
        for rd_raw in runs_dirs:
            if rd_raw is None:
                continue
            try:
                rd = pathlib.Path(rd_raw)
            except (TypeError, ValueError):
                continue
            for variant in variants:
                try:
                    if (rd / variant).exists():
                        return True
                except (OSError, ValueError):
                    continue
        return False

    def _thread_is_active(self, sess: dict, sid: str, safety: SafetyContext, pid_alive_fn: Any, warm_fn: Any) -> bool:
        forms = _session_id_forms(sess) or ([sid] if sid else [])
        if any(form in safety.active_thread_ids for form in forms):
            return True
        pid = sess.get("pid")
        if pid and pid_alive_fn is not None:
            try:
                if pid_alive_fn(pid):
                    return True
            except Exception:
                pass
        if warm_fn is not None and sid:
            try:
                if warm_fn(sid):
                    return True
            except Exception:
                pass
        return False

    # -- config -----------------------------------------------------------------------

    def _read_config_file(self) -> dict[str, Any]:
        data = _read_json_file(self._config_path())
        return data if isinstance(data, dict) else {}

    def get_config(self) -> dict[str, Any]:
        return normalize_config(self._read_config_file())

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        clean = validate_config_patch(patch)
        current = self.get_config()
        current.update(clean)
        if not self._write_config_file(current):
            raise RuntimeError(f"could not write janitor config to {self._config_path()}")
        sched = self._get_scheduler()
        if sched is not None:
            try:
                sync_janitor_schedule(sched, current)
            except Exception:
                pass  # Config is saved; schedule sync is best-effort.
        return current

    def _write_config_file(self, data: dict[str, Any]) -> bool:
        return _atomic_write_json(self._config_path(), data)

    # -- audit --------------------------------------------------------------------------

    def append_audit(self, entry: dict[str, Any]) -> None:
        """Append one JSONL line. Never truncates; never raises into callers."""
        path = self._audit_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            record = dict(entry)
            record.setdefault("ts", _utc_now_iso())
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except (OSError, ValueError):
            pass

    def read_recent_audit(self, limit: int = 25) -> list[dict[str, Any]]:
        """Newest-first audit entries; malformed lines are ignored."""
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            limit = 25
        if limit <= 0:
            return []
        try:
            with open(self._audit_path(), "r", encoding="utf-8") as fh:
                lines = fh.readlines()
        except OSError:
            return []
        entries: list[dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                entries.append(rec)
        return entries[-limit:][::-1]

    # -- worktree scan cursor state (wp-4y0.37) -------------------------------------------

    def _read_worktree_cursor_state(self) -> dict[str, Any]:
        """Load the persisted worktree-scan cursors; malformed shapes fall back to empty."""
        data = _read_json_file(self._state_path())
        if not isinstance(data, dict):
            return {}
        out: dict[str, Any] = {}
        cursors: dict[str, int] = {}
        cursors_raw = data.get("worktrees_cursor")
        if isinstance(cursors_raw, dict):
            for raw_key, raw_val in cursors_raw.items():
                key = str(raw_key or "").strip()
                if not key:
                    continue
                try:
                    val = int(raw_val)
                except (TypeError, ValueError):
                    continue
                if val >= 0:
                    cursors[key] = val
        if cursors:
            out["worktrees_cursor"] = cursors
        try:
            root_cursor = int(data.get("worktrees_root_cursor", 0))
        except (TypeError, ValueError):
            root_cursor = 0
        out["worktrees_root_cursor"] = max(0, root_cursor)
        return out

    def _write_worktree_cursor_state(self, cursors: dict[str, int], root_cursor: int) -> bool:
        """Persist the cursors atomically (sibling temp + ``os.replace``)."""
        payload = {
            "worktrees_cursor": {
                str(key): int(val) for key, val in sorted(cursors.items()) if int(val) > 0
            },
            "worktrees_root_cursor": max(0, int(root_cursor)),
        }
        return _atomic_write_json(self._state_path(), payload)

    # -- status ---------------------------------------------------------------------------

    def _hydrate_last_run(self, rec: Any) -> dict[str, Any] | None:
        """Rebuild a ``last_run`` summary from one audit record (wp-4y0.37).

        Used when the service restarted and ``self._last_run`` is empty: the
        status endpoint must not report ``last_run: null`` while prior runs
        exist in the append-only audit log.
        """
        if not isinstance(rec, dict):
            return None
        summary = rec.get("summary")
        if not isinstance(summary, dict):
            summary = {}
        actions = rec.get("actions")
        if not isinstance(actions, list):
            actions = []
        skipped_by_reason = rec.get("skipped_by_reason")
        if not isinstance(skipped_by_reason, dict):
            skipped_by_reason = {}
        budget = rec.get("budget")
        if not isinstance(budget, dict):
            budget = {}
        return {
            "run_id": rec.get("run_id"),
            "trigger": rec.get("trigger"),
            "dry_run": rec.get("dry_run"),
            "finished_at": rec.get("ts"),
            "elapsed_ms": rec.get("elapsed_ms"),
            "summary": summary,
            "truncated": rec.get("truncated"),
            "budget": budget,
            "action_count": len(actions),
            "skipped_count": sum(
                val for val in skipped_by_reason.values() if isinstance(val, int) and not isinstance(val, bool)
            ),
            "actions_sample": actions[:10],
            "hydrated_from_audit": True,
        }

    def get_status(self, *, audit_limit: int = 20) -> dict[str, Any]:
        cfg = self.get_config()
        sched = self._get_scheduler()
        schedule_rec: Any = None
        if sched is not None:
            getter = getattr(sched, "get_schedule", None)
            if callable(getter):
                schedule_rec = self._safe_call(getter, None, JANITOR_SCHEDULE_ID)
        recent_audit = self.read_recent_audit(limit=audit_limit)
        last_run = self._last_run
        if last_run is None and recent_audit:
            # Restart hydration: cache the newest completed run from the audit
            # log once, so /api/janitor/status never shows last_run: null when
            # prior runs exist. Genuinely empty logs still report None.
            hydrated = self._hydrate_last_run(recent_audit[0])
            if hydrated is not None:
                last_run = hydrated
                self._last_run = hydrated
        return {
            "ok": True,
            "config": cfg,
            "enabled": cfg["enabled"],
            "cron": cfg["cron"],
            "dry_run_default": cfg["dry_run_default"],
            "running": self._run_lock.locked(),
            "active_run_id": self._active_run_id,
            "last_run": last_run,
            "recent_audit": recent_audit,
            "config_path": str(self._config_path()),
            "audit_path": str(self._audit_path()),
            "schedule_id": JANITOR_SCHEDULE_ID,
            "schedule": schedule_rec,
        }

    # -- safety context ----------------------------------------------------------------------

    def _build_safety_context(self, sessions: list[dict[str, Any]], now_ts: float) -> SafetyContext:
        safety = SafetyContext(now_ts)
        # Config-stored pinned_ids and manual_unarchived_ids (authoritative in wolfeden.json).
        cfg_snap = self._safe_call(self._adapter("read_config"), {})
        if isinstance(cfg_snap, dict):
            for raw_pid in (cfg_snap.get("pinned_ids") or ()):
                ptid = str(raw_pid or "").strip()
                if ptid:
                    safety.protect(ptid, "pinned")
            for raw_mid in (cfg_snap.get("manual_unarchived_ids") or ()):
                mtid = str(raw_mid or "").strip()
                if mtid:
                    safety.protect(mtid, "manual_unarchived")
        # In-flight provider runs (active in server memory).
        provider_raw = self._safe_call(self._adapter("active_provider_run_ids"), set())
        provider_runs = {
            str(x).strip()
            for x in (provider_raw if isinstance(provider_raw, (set, list, tuple, frozenset)) else [])
            if str(x or "").strip()
        }
        for prid in provider_runs:
            safety.protect(prid, "active_thread", active=True)
        # Den lead seat: never archived, never pruned around. wp-4y0.61: the
        # configured seat thread joins lead_ids too, so the session loop and
        # phase 1b agree on exactly which threads are live seats.
        lead_ids: set[str] = set()
        den = self._safe_call(self._adapter("load_den_lead"), {})
        if isinstance(den, dict) and den:
            den_tid = str(den.get("thread_id") or den.get("id") or "").strip()
            den_cwd = den.get("cwd") or den.get("root_cwd")
            if den_cwd:
                safety.bind_cwd(den_cwd)
            if den_tid:
                lead_ids.add(den_tid)
                safety.protect(den_tid, "den_lead", active=True)
        # Projects: bind CWDs, protect every Lead Alpha seat, and note unread inboxes.
        projects = _extract_projects(self._safe_call(self._adapter("load_projects_state"), {}))
        unread_roots: set[str] = set()
        unread_lead_ids: set[str] = set()
        for pid, rec in projects:
            cwd = rec.get("root_cwd") or rec.get("cwd")
            if cwd:
                safety.bind_cwd(cwd)
            proj_leads: list[str] = []
            for lead_key in ("lead_thread_id", "lead_id", "alpha_id", "lead_session_id", "manager_id", "manager_session_id"):
                val = rec.get(lead_key)
                if val and str(val).strip():
                    tid = str(val).strip()
                    lead_ids.add(tid)
                    proj_leads.append(tid)
                    break
            # wp-4y0.61: registered Domain-Alpha seats are live seats too.
            lead_ids.update(_domain_alpha_seat_ids(rec))
            # Multi-Pack Projects v3: protect every Pack's lead seat (not just the primary mirror)
            # and bind any Pack-specific CWD/worktree.
            packs = rec.get("packs")
            if isinstance(packs, list):
                for pack in packs:
                    if not isinstance(pack, dict):
                        continue
                    pack_cwd = pack.get("root_cwd") or pack.get("cwd") or pack.get("worktree") or pack.get("worktree_path")
                    if pack_cwd:
                        safety.bind_cwd(pack_cwd)
                    for lead_key in ("lead_thread_id", "lead_id", "alpha_id", "lead_session_id"):
                        val = pack.get(lead_key)
                        if val and str(val).strip():
                            tid = str(val).strip()
                            lead_ids.add(tid)
                            proj_leads.append(tid)
                            break
                    lead_ids.update(_domain_alpha_seat_ids(pack))
            if not pid:
                continue
            inbox = self._safe_call(self._adapter("unread_inbox_count"), 0, pid)
            try:
                inbox_n = int(inbox)
            except (TypeError, ValueError):
                inbox_n = 0
            if inbox_n > 0:
                safety.projects_with_unread_inbox.add(pid)
                if cwd:
                    key = _norm_cwd_key(cwd)
                    if key:
                        unread_roots.add(key)
                for tid in proj_leads:
                    unread_lead_ids.add(tid)
        for lead_id in lead_ids:
            safety.protect(lead_id, "lead_alpha", active=True)
        for lead_id in unread_lead_ids:
            safety.protect(lead_id, "unread_inbox_lead", active=True)
        # wp-4y0.61: phase 1b needs the same live-seat set to tell configured
        # seats apart from stale non-seat alphas.
        safety.live_seat_ids = set(lead_ids)
        # Sessions: active / live / lead seats are protected; everyone binds CWD.
        pid_alive_fn = self._adapter("pid_alive")
        warm_fn = self._adapter("is_warm_busy")
        for sess in sessions:
            sid = str(sess.get("id") or "").strip()
            if not sid:
                continue
            forms = _session_id_forms(sess)
            archived = bool(sess.get("archived"))
            cwd = sess.get("root_cwd") or sess.get("cwd") or sess.get("worktree") or sess.get("worktree_path")
            if not archived and cwd:
                safety.bind_cwd(cwd)
            if bool(sess.get("pinned")) or any(f in safety.protected_thread_ids and safety.protect_reason(f) == "pinned" for f in forms):
                safety.protect_session(sess, "pinned")
            if bool(sess.get("manual_unarchived")) or any(f in safety.protected_thread_ids and safety.protect_reason(f) == "manual_unarchived" for f in forms):
                safety.protect_session(sess, "manual_unarchived")
            if any(f in lead_ids for f in forms):
                safety.protect_session(sess, "lead_alpha", active=True)
            if any(f in unread_lead_ids for f in forms):
                safety.protect_session(sess, "unread_inbox_lead", active=True)
            if archived:
                continue
            status = str(sess.get("status") or "").strip().lower()
            role = _session_role(sess)
            is_superseded = _is_superseded_rotated(sess)
            # wp-4y0.61: only a thread actually configured as a seat (Den Lead,
            # project/pack lead, Domain Alpha) is a live seat. A role label or
            # is_lead flag alone no longer protects a thread forever; running /
            # warm / pending ones are still protected below as active threads.
            is_live_seat = any(f in lead_ids for f in forms) and not is_superseded
            has_pending_approval = int(sess.get("pending_approval_count") or 0) > 0
            is_active = status in ACTIVE_THREAD_STATUSES or has_pending_approval or any(f in provider_runs for f in forms)
            if not is_active:
                pid = sess.get("pid")
                if pid and pid_alive_fn is not None:
                    try:
                        is_active = bool(pid_alive_fn(pid))
                    except Exception:
                        is_active = False
            if not is_active and warm_fn is not None:
                try:
                    is_active = bool(warm_fn(sid))
                except Exception:
                    is_active = False
            if is_active or is_live_seat:
                reason = "lead_alpha" if is_live_seat and not is_active else "active_thread"
                safety.protect_session(sess, reason, active=True)
            elif is_superseded:
                # A superseded old Alpha shift (rotated_to set) is no longer a
                # Lead Alpha seat: it becomes archiveable in phase 1b. Active
                # Lead Alpha seats and the Den Lead stay protected above.
                pass
            if cwd and unread_roots and is_live_seat:
                key = _norm_cwd_key(cwd)
                if key and key in unread_roots:
                    safety.protect_session(sess, "unread_inbox_lead", active=True)
        # Threads linked to beads that are not closed stay protected. When bead
        # statuses are unavailable every linked thread is protected (fail-safe).
        for pid, links_path, cwd in self._find_beads_links_files():
            data = _read_json_file(links_path)
            if not isinstance(data, dict):
                continue
            links = data.get("links")
            if not isinstance(links, dict):
                continue
            beads = self._beads_for_project(safety, pid, cwd)
            for bid, link_rec in links.items():
                if not isinstance(link_rec, dict):
                    continue
                if beads is not None:
                    bead = beads.get(str(bid))
                    if isinstance(bead, dict) and str(bead.get("status") or "").strip().lower() == "closed":
                        continue
                tids = [str(t).strip() for t in (link_rec.get("thread_ids") or []) if str(t).strip()]
                beta = link_rec.get("active_beta_id")
                if beta and str(beta).strip():
                    tids.append(str(beta).strip())
                reason = "bead_status_unknown" if beads is None else "linked_open_bead"
                for tid in tids:
                    safety.protect(tid, reason)
        return safety

    def _find_beads_links_files(self) -> list[tuple[str, pathlib.Path, str | None]]:
        """``(project_id, beads-links.json path, cwd or None)`` per project."""
        out: list[tuple[str, pathlib.Path, str | None]] = []
        seen: set[str] = set()
        projects_dir_raw = self._safe_call(self._adapter("projects_dir"), None)
        try:
            projects_dir = pathlib.Path(projects_dir_raw) if projects_dir_raw else None
        except (TypeError, ValueError):
            projects_dir = None
        projects = _extract_projects(self._safe_call(self._adapter("load_projects_state"), {}))
        cwd_by_pid: dict[str, str] = {}
        for pid, rec in projects:
            cwd = rec.get("root_cwd") or rec.get("cwd")
            if pid and cwd:
                cwd_by_pid[pid] = str(cwd)
        if projects_dir is not None:
            try:
                children = sorted(projects_dir.iterdir())
            except (OSError, ValueError):
                children = []
            for child in children:
                try:
                    if not child.is_dir():
                        continue
                except OSError:
                    continue
                pid = child.name
                if not pid or pid in seen or is_protected_path(child):
                    continue
                links_path = child / "beads-links.json"
                try:
                    if links_path.is_file():
                        out.append((pid, links_path, cwd_by_pid.get(pid)))
                        seen.add(pid)
                except OSError:
                    continue
        for pid, rec in projects:
            if not pid or pid in seen or projects_dir is None:
                continue
            cwd = rec.get("root_cwd") or rec.get("cwd")
            links_path = projects_dir / pid / "beads-links.json"
            try:
                if links_path.is_file():
                    out.append((pid, links_path, str(cwd) if cwd else None))
                    seen.add(pid)
            except (OSError, ValueError):
                continue
        return out

    def _beads_for_project(self, safety: SafetyContext, pid: str, cwd: Any) -> dict[str, dict[str, Any]] | None:
        """Cached ``bd`` lookup for a project; ``None`` means unavailable."""
        if not pid:
            return None
        if pid in safety.beads_by_project:
            return safety.beads_by_project[pid]
        result: dict[str, dict[str, Any]] | None = None
        fn = self._adapter("list_beads_for_project")
        if fn is not None and cwd:
            raw = self._safe_call(fn, None, cwd)
            if isinstance(raw, list):
                result = {}
                for rec in raw:
                    if isinstance(rec, dict):
                        bid = str(rec.get("id") or rec.get("bead_id") or "").strip()
                        if bid:
                            result[bid] = rec
            elif isinstance(raw, dict):
                result = {}
                for key, rec in raw.items():
                    if isinstance(rec, dict):
                        result[str(key)] = rec
        safety.beads_by_project[pid] = result
        return result

    # -- tick -------------------------------------------------------------------------------

    def run_tick(
        self,
        *,
        dry_run: bool | None = None,
        trigger: str = "manual",
        now_ts: float | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run one bounded janitor pass. Non-blocking: a second call while busy
        returns ``{"ok": False, "status": "already_running"}``."""
        cfg, effective_dry_run = self._prepare_tick_config(dry_run=dry_run, overrides=overrides)
        if not self._run_lock.acquire(blocking=False):
            return {"ok": False, "status": "already_running", "error": "already_running", "dry_run": effective_dry_run}
        started = time.time()
        run_id = f"janitor-{uuid.uuid4().hex[:12]}"
        return self._run_tick_locked(
            cfg=cfg,
            effective_dry_run=effective_dry_run,
            trigger=trigger,
            now_ts=now_ts,
            run_id=run_id,
            started=started,
        )

    def trigger_tick_async(
        self,
        *,
        dry_run: bool | None = None,
        trigger: str = "manual",
        now_ts: float | None = None,
        overrides: dict[str, Any] | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Reserve and spawn a janitor tick on a daemon thread; returns immediately.

        Emits ``janitor_started`` before returning and ``janitor_run`` when the tick
        finishes (both best-effort through ``on_event``). Invalid ``overrides`` still
        raise ``ValueError`` synchronously so callers can answer 400 at once. A second
        call while a tick holds the lock gets ``{"ok": False, "status": "already_running"}``.
        """
        cfg, effective_dry_run = self._prepare_tick_config(dry_run=dry_run, overrides=overrides)
        if not self._run_lock.acquire(blocking=False):
            return {"ok": False, "status": "already_running", "error": "already_running", "dry_run": effective_dry_run}
        started = time.time()
        started_iso = _utc_now_iso(started)
        run_id = f"janitor-{uuid.uuid4().hex[:12]}"
        self._active_run_id = run_id
        self._active_dry_run = effective_dry_run
        if callable(on_event):
            try:
                on_event(
                    "janitor_started",
                    {
                        "run_id": run_id,
                        "dry_run": effective_dry_run,
                        "trigger": str(trigger or "manual"),
                        "status": "running",
                        "ts": started_iso,
                    },
                )
            except Exception:
                pass

        def _worker() -> None:
            try:
                res = self._run_tick_locked(
                    cfg=cfg,
                    effective_dry_run=effective_dry_run,
                    trigger=trigger,
                    now_ts=now_ts,
                    run_id=run_id,
                    started=started,
                )
            except Exception as exc:
                res = {
                    "ok": False,
                    "run_id": run_id,
                    "dry_run": effective_dry_run,
                    "trigger": str(trigger or "manual"),
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            if callable(on_event):
                try:
                    on_event(
                        "janitor_run",
                        {
                            "run_id": run_id,
                            "dry_run": effective_dry_run,
                            "trigger": str(trigger or "manual"),
                            "ok": bool(res.get("ok")),
                            "status": res.get("status") or ("ok" if res.get("ok") else "error"),
                            "summary": res.get("summary"),
                            "actions": res.get("actions"),
                            "skipped": res.get("skipped"),
                            "budget": res.get("budget"),
                            "worktrees_report": res.get("worktrees_report"),
                            "worktrees_scan": res.get("worktrees_scan"),
                            "error": res.get("error"),
                        },
                    )
                except Exception:
                    pass

        t = threading.Thread(target=_worker, name=f"wolfeden-janitor-{run_id}", daemon=True)
        try:
            t.start()
        except Exception as exc:
            self._active_run_id = None
            self._active_dry_run = None
            self._run_lock.release()
            if callable(on_event):
                try:
                    on_event(
                        "janitor_run",
                        {
                            "run_id": run_id,
                            "dry_run": effective_dry_run,
                            "trigger": str(trigger or "manual"),
                            "ok": False,
                            "status": "error",
                            "error": f"{type(exc).__name__}: {exc}",
                        },
                    )
                except Exception:
                    pass
            raise
        return {
            "ok": True,
            "run_id": run_id,
            "status": "running",
            "dry_run": effective_dry_run,
            "trigger": str(trigger or "manual"),
            "started_at": started_iso,
        }

    def _prepare_tick_config(
        self,
        *,
        dry_run: bool | None = None,
        overrides: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Resolve cfg + effective dry_run before the run lock is touched, so invalid
        overrides raise ``ValueError`` synchronously (HTTP 400 stays immediate)."""
        cfg = self.get_config()
        if overrides:
            if not isinstance(overrides, dict):
                raise ValueError("overrides must be a dict")
            cfg.update(validate_config_patch(overrides))
        if dry_run is None:
            effective_dry_run = bool(cfg["dry_run_default"])
        else:
            effective_dry_run = bool(dry_run)
        return cfg, effective_dry_run

    def _run_tick_locked(
        self,
        *,
        cfg: dict[str, Any],
        effective_dry_run: bool,
        trigger: str,
        now_ts: float | None,
        run_id: str,
        started: float,
    ) -> dict[str, Any]:
        """Run the full tick. The caller must already hold ``self._run_lock``; this
        method owns clearing the active-run state and releasing the lock in ``finally``."""
        self._active_run_id = run_id
        self._active_dry_run = effective_dry_run
        try:
            now = float(now_ts) if now_ts is not None else started
            started_iso = _utc_now_iso(started)
            sessions_raw = self._safe_call(self._adapter("list_sessions"), [])
            sessions = [s for s in sessions_raw if isinstance(s, dict)] if isinstance(sessions_raw, list) else []
            try:
                safety = self._build_safety_context(sessions, now)
            except Exception as exc:
                # Guardrails could not be built: abort rather than act blind.
                return {
                    "ok": False,
                    "run_id": run_id,
                    "trigger": str(trigger or "manual"),
                    "dry_run": effective_dry_run,
                    "status": "safety_build_failed",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            tick = _Tick(
                run_id=run_id,
                cfg=cfg,
                trigger=str(trigger or "manual"),
                dry_run=effective_dry_run,
                now=now,
                budget=TickBudget(int(cfg["max_items_per_tick"])),
                safety=safety,
            )
            tick.sessions = sessions
            phase_errors: list[dict[str, Any]] = []
            for name, phase in (
                ("threads", self._phase_threads),
                ("surfaces", self._phase_surfaces),
                ("artifacts", self._phase_artifacts),
                ("beads_links", self._phase_beads_links),
                ("worktrees", self._phase_worktrees),
                ("initiatives", self._phase_initiatives),
                ("agy_orphan_reaper", self._phase_agy_orphan_reaper),
                ("leaked_projects", self._phase_leaked_projects),
                ("orphan_avatars", self._phase_orphan_avatars),
            ):
                try:
                    phase(tick)
                except Exception as exc:  # A crashed phase must not lose the audit.
                    phase_errors.append({"phase": name, "error": f"{type(exc).__name__}: {exc}"})
            finished = time.time()
            elapsed_ms = round((finished - started) * 1000.0, 1)
            finished_iso = _utc_now_iso(finished)
            wt_scan = dict(tick.worktrees_stats)
            init_audit: dict[str, Any] = {
                "checked_projects": int(tick.initiatives_report.get("checked_projects", 0)),
                "skipped_projects": int(tick.initiatives_report.get("skipped_projects", 0)),
                "orphaned_beads_count": int(tick.initiatives_report.get("orphaned_beads_count", 0)),
                "drifted_initiatives_count": int(tick.initiatives_report.get("drifted_initiatives_count", 0)),
                "orphaned_beads": list(tick.initiatives_report.get("orphaned_beads") or ()),
                "drifted_initiatives": list(tick.initiatives_report.get("drifted_initiatives") or ()),
                "samples_truncated": bool(tick.initiatives_report.get("samples_truncated", False)),
                "read_only": True,
            }
            agy_reaper_report: dict[str, Any] = dict(tick.agy_orphan_reaper_report)
            leaked_report: dict[str, Any] = dict(tick.leaked_projects_report)
            orphan_report: dict[str, Any] = dict(tick.orphan_avatars_report)
            phases_payload: dict[str, Any] = {
                "initiatives": init_audit,
                "agy_orphan_reaper": agy_reaper_report,
                "leaked_projects": leaked_report,
                "orphan_avatars": orphan_report,
            }
            any_truncated = bool(
                tick.budget.truncated
                or wt_scan["truncated"]
                or leaked_report.get("truncated")
                or orphan_report.get("truncated")
            )
            summary: dict[str, Any] = {
                "actions": len(tick.actions),
                "skipped": len(tick.skipped),
                "worktrees_reported": len(tick.worktrees_report),
                "worktrees_inspected": wt_scan["inspected_count"],
                "worktrees_total": wt_scan["total_worktrees"],
                "worktrees_truncated": wt_scan["truncated"],
                "worktrees_scan": wt_scan,
                "initiatives": init_audit,
                "initiatives_checked_projects": init_audit["checked_projects"],
                "orphaned_beads_count": init_audit["orphaned_beads_count"],
                "drifted_initiatives_count": init_audit["drifted_initiatives_count"],
                "agy_orphan_reaper": agy_reaper_report,
                "agy_orphans_found": int(agy_reaper_report.get("orphans_found", 0)),
                "agy_orphans_reaped": int(agy_reaper_report.get("orphans_reaped", 0)),
                "agy_reclaimed_mb": float(agy_reaper_report.get("reclaimed_mb", 0.0)),
                "leaked_projects": leaked_report,
                "leaked_projects_checked": int(leaked_report.get("checked", 0)),
                "leaked_projects_pruned": int(leaked_report.get("pruned", 0)),
                "leaked_projects_would_prune": int(leaked_report.get("would_prune", 0)),
                "orphan_avatars": orphan_report,
                "orphan_avatars_found": int(orphan_report.get("orphan_avatars_found", 0)),
                "orphan_avatars_deleted": int(orphan_report.get("orphan_avatars_deleted", 0)),
                "stale_avatar_temps_deleted": int(
                    orphan_report.get("stale_avatar_temps_deleted", 0)
                ),
                "budget_used": tick.budget.used,
                "truncated": any_truncated,
                "dry_run": effective_dry_run,
                "phase_errors": phase_errors,
            }
            skipped_by_reason: dict[str, int] = {}
            for item in tick.skipped:
                reason = str(item.get("reason") or "unknown")
                skipped_by_reason[reason] = skipped_by_reason.get(reason, 0) + 1
            self.append_audit({
                "run_id": run_id,
                "ts": finished_iso,
                "trigger": tick.trigger,
                "dry_run": effective_dry_run,
                "elapsed_ms": elapsed_ms,
                "summary": summary,
                "truncated": any_truncated,
                "budget": tick.budget.to_dict(),
                "actions": tick.actions[:50],
                "skipped_by_reason": skipped_by_reason,
            })
            self._last_run = {
                "run_id": run_id,
                "trigger": tick.trigger,
                "dry_run": effective_dry_run,
                "started_at": started_iso,
                "finished_at": finished_iso,
                "elapsed_ms": elapsed_ms,
                "summary": summary,
                "phases": phases_payload,
                "initiatives": init_audit,
                "agy_orphan_reaper": agy_reaper_report,
                "leaked_projects": leaked_report,
                "orphan_avatars": orphan_report,
                "truncated": any_truncated,
                "budget": tick.budget.to_dict(),
                "action_count": len(tick.actions),
                "skipped_count": len(tick.skipped),
                "actions_sample": tick.actions[:10],
            }
            return {
                "ok": True,
                "run_id": run_id,
                "trigger": tick.trigger,
                "dry_run": effective_dry_run,
                "started_at": started_iso,
                "finished_at": finished_iso,
                "elapsed_ms": elapsed_ms,
                "summary": summary,
                "phases": phases_payload,
                "initiatives": init_audit,
                "agy_orphan_reaper": agy_reaper_report,
                "leaked_projects": leaked_report,
                "orphan_avatars": orphan_report,
                "truncated": any_truncated,
                "actions": tick.actions,
                "skipped": tick.skipped,
                "worktrees_report": tick.worktrees_report,
                "worktrees_scan": wt_scan,
                "budget": tick.budget.to_dict(),
                "audit_logged": True,
            }
        finally:
            self._active_run_id = None
            self._active_dry_run = None
            self._run_lock.release()

    # -- phase 1: threads --------------------------------------------------------------------

    def _phase_threads(self, tick: _Tick) -> None:
        cfg = tick.cfg
        now = tick.now
        budget = tick.budget
        dry_run = tick.dry_run
        safety = tick.safety
        sessions = tick.sessions
        min_idle_s = float(cfg["min_idle_hours"]) * 3600.0

        read_config_fn = self._adapter("read_config")
        write_config_fn = self._adapter("write_config")
        if read_config_fn is None or write_config_fn is None:
            tick.skipped.append({"phase": "threads", "reason": "config_adapters_unavailable"})
            return
        conf = self._safe_call(read_config_fn, None)
        if not isinstance(conf, dict):
            tick.skipped.append({"phase": "threads", "reason": "read_config_failed"})
            return

        # -- 1a. Reconcile zombie harness threads (meta stuck on "running"). --
        reconciled_ids: set[str] = set()
        find_harness = self._adapter("find_harness_files")
        reconcile_fn = self._adapter("reconcile_harness_status")
        update_meta_fn = self._adapter("update_harness_meta_atomic")
        harness_sessions = [s for s in sessions if str(s.get("id") or "").startswith("harness")]
        if harness_sessions:
            if find_harness is None or reconcile_fn is None or update_meta_fn is None:
                tick.skipped.append({"phase": "threads", "reason": "harness_adapters_unavailable", "count": len(harness_sessions)})
            else:
                provider_raw = self._safe_call(self._adapter("active_provider_run_ids"), set())
                provider_runs = {str(x).strip() for x in (provider_raw if isinstance(provider_raw, (set, list, tuple, frozenset)) else []) if str(x or "").strip()}
                pid_alive_fn = self._adapter("pid_alive")
                warm_fn = self._adapter("is_warm_busy")
                for sess in harness_sessions:
                    sid = str(sess.get("id") or "").strip()
                    if not sid:
                        continue
                    run_id = _harness_run_id(sess, sid)
                    if not run_id:
                        continue
                    if sid in provider_runs or run_id in provider_runs:
                        tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": "harness_provider_active"})
                        continue
                    if self._thread_is_active(sess, sid, safety, pid_alive_fn, warm_fn):
                        tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": safety.protect_reason(sid) or "thread_active"})
                        continue
                    try:
                        found = find_harness(run_id)
                    except Exception:
                        found = None
                    if not isinstance(found, tuple) or len(found) != 2:
                        continue
                    meta_path, events_path = found
                    if meta_path is None:
                        continue
                    meta = _read_json_file(pathlib.Path(meta_path))
                    if not isinstance(meta, dict):
                        continue
                    if str(meta.get("status") or "").strip().lower() != "running":
                        continue
                    try:
                        reconciled = reconcile_fn(meta, events_path, canonical_id=sid, now_ts=now)
                    except Exception as exc:
                        tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": "reconcile_failed", "error": str(exc)[:200]})
                        continue
                    reconciled_status = str(reconciled or "").strip().lower()
                    if reconciled_status not in TERMINAL_THREAD_STATUSES:
                        tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": "reconciled_not_terminal"})
                        continue
                    if not budget.try_consume():
                        tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": "budget_exhausted"})
                        continue
                    if dry_run:
                        tick.actions.append({"phase": "threads", "action": "would_reconcile_zombie_harness", "thread_id": sid, "run_id": run_id, "status": reconciled_status})
                    else:
                        updates = {"status": reconciled_status, "finished_at": _utc_now_iso(now), "reconciled_by_janitor": True}
                        try:
                            update_meta_fn(pathlib.Path(meta_path), updates, run_id=run_id)
                        except Exception as exc:
                            tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": "meta_update_failed", "error": str(exc)[:200]})
                            continue
                        tick.actions.append({"phase": "threads", "action": "reconciled_zombie_harness", "thread_id": sid, "run_id": run_id, "status": reconciled_status})
                    reconciled_ids.add(sid)

        # -- 1b. Archive stale terminal pup/reviewer, rotated, ad-hoc worktree beta,
        #         blocked-worker, orphaned-beta and stale non-seat-alpha threads. --
        set_archived_fn = self._adapter("set_threads_archived")
        existing_archived_set = {
            str(x).strip()
            for x in (conf.get("archived_ids") if isinstance(conf.get("archived_ids"), list) else ())
            if str(x or "").strip()
        }
        project_root_cwds: set[str] = set()
        for _pid, prec in _extract_projects(self._safe_call(self._adapter("load_projects_state"), {})):
            pcwd = prec.get("root_cwd") or prec.get("cwd")
            pkey = _norm_cwd_key(pcwd)
            if pkey:
                project_root_cwds.add(pkey)
        sessions_by_id: dict[str, dict] = {}
        for _s in sessions:
            for _f in _session_id_forms(_s):
                sessions_by_id.setdefault(_f, _s)
        newly_archived: set[str] = set()
        fallback_new_ids: set[str] = set()
        for sess in sessions:
            sid = str(sess.get("id") or "").strip()
            forms = _session_id_forms(sess)
            if not sid or bool(sess.get("archived")) or any(f in existing_archived_set for f in forms):
                continue
            role = _session_role(sess)
            status = str(sess.get("status") or "").strip().lower()
            is_pup_reviewer = _role_is_pup_or_reviewer(role)
            is_superseded = _is_superseded_rotated(sess)
            is_adhoc_beta = _is_adhoc_worktree_beta(sess, project_root_cwds)
            # wp-4y0.61: narrower eligibility. A live seat (configured Den Lead,
            # project/pack lead or Domain Alpha) is never stale-cleaned here; a
            # terminal alpha that is no longer a seat is. Blocked pup/reviewer/
            # cron workers and finished Betas whose lead seat is gone get their
            # own longer idle floors below.
            is_live_seat = any(f in safety.live_seat_ids for f in forms)
            is_non_seat_alpha = role in ("alpha", "lead", "manager", "main") and not is_live_seat
            is_blocked_worker = status == "blocked" and (is_pup_reviewer or role == "cron")
            is_orphaned_beta = (
                role == "beta"
                and status in TERMINAL_THREAD_STATUSES
                and not is_live_seat
                and not is_superseded
                and _parent_thread_is_dead(sess, sessions_by_id, existing_archived_set, safety)
            )
            if not (
                is_pup_reviewer
                or is_superseded
                or is_adhoc_beta
                or sid in reconciled_ids
                or is_non_seat_alpha
                or is_blocked_worker
                or is_orphaned_beta
            ):
                continue
            if status not in TERMINAL_THREAD_STATUSES and sid not in reconciled_ids and not is_blocked_worker:
                continue
            last_ts = _session_last_activity(sess)
            if last_ts is None:
                tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": "unknown_last_activity"})
                continue
            # Per-category idle floor: blocked workers and orphaned Betas wait
            # longer than the plain min_idle threshold before they may go.
            idle_floor_s = min_idle_s
            if is_blocked_worker:
                idle_floor_s = max(idle_floor_s, STALE_BLOCKED_PUP_MIN_IDLE_HOURS * 3600.0)
            elif is_orphaned_beta:
                idle_floor_s = max(idle_floor_s, STALE_ORPHANED_BETA_MIN_IDLE_HOURS * 3600.0)
            if now - last_ts < idle_floor_s:
                tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": "below_idle_threshold"})
                continue
            guard_reason = None
            for form in forms:
                if form in safety.protected_thread_ids:
                    reason = safety.protect_reason(form) or "protected_thread"
                    if is_orphaned_beta and reason == "linked_open_bead":
                        # wp-4y0.61: a Beta whose lead seat is gone is
                        # archiveable even while its Bead is still open — the
                        # open-bead guard must not hold an orphan forever.
                        continue
                    guard_reason = reason
                    break
            if guard_reason is not None:
                tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": guard_reason})
                continue
            if not budget.try_consume():
                tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": "budget_exhausted"})
                continue
            if sid in reconciled_ids:
                archive_reason = "reconciled_zombie"
            elif is_superseded:
                archive_reason = "superseded_rotated"
            elif is_adhoc_beta:
                archive_reason = "adhoc_worktree_beta"
            elif is_orphaned_beta:
                archive_reason = "stale_orphaned_beta"
            elif is_blocked_worker:
                archive_reason = "stale_blocked_pup"
            elif is_non_seat_alpha:
                archive_reason = "stale_non_seat_alpha"
            else:
                archive_reason = "stale_pup_reviewer"
            if dry_run:
                tick.actions.append({
                    "phase": "threads",
                    "action": "would_archive_thread",
                    "thread_id": sid,
                    "role": role or None,
                    "ids": forms,
                    "archive_reason": archive_reason,
                })
                newly_archived.update(forms)
                continue
            if set_archived_fn is not None:
                try:
                    set_archived_fn(forms, True, sessions=sessions)
                except Exception as exc:
                    tick.skipped.append({"phase": "threads", "thread_id": sid, "reason": "set_archived_failed", "error": str(exc)[:200]})
                    continue
                tick.actions.append({
                    "phase": "threads",
                    "action": "archived_thread",
                    "thread_id": sid,
                    "role": role or None,
                    "ids": forms,
                    "archive_reason": archive_reason,
                })
            else:
                fallback_new_ids.update(forms)
                tick.actions.append({
                    "phase": "threads",
                    "action": "archived_thread",
                    "thread_id": sid,
                    "role": role or None,
                    "ids": forms,
                    "archive_reason": archive_reason,
                    "via": "write_config",
                })
            newly_archived.update(forms)

        # -- 1b'. Consolidated archived_ids write when no set_threads_archived hook. --
        if fallback_new_ids:
            existing = conf.get("archived_ids")
            existing_ids = {str(x).strip() for x in existing if str(x or "").strip()} if isinstance(existing, list) else set()
            merged = sorted(existing_ids | fallback_new_ids)
            if budget.try_consume():
                try:
                    write_config_fn({"archived_ids": merged})
                    tick.actions.append({"phase": "threads", "action": "wrote_archived_ids", "added": sorted(fallback_new_ids), "count": len(merged)})
                except Exception as exc:
                    tick.skipped.append({"phase": "threads", "reason": "write_config_failed", "error": str(exc)[:200]})
            else:
                tick.skipped.append({"phase": "threads", "reason": "budget_exhausted", "detail": "archived_ids"})

        # -- 1c. Compact archived_ids (prune dangling ids, canonicalize aliases). --
        if newly_archived and not dry_run:
            fresh_conf = self._safe_call(read_config_fn, None)
            if isinstance(fresh_conf, dict):
                conf = fresh_conf
        gc_fn = self._adapter("gc_archived_ids")
        archived_ids_raw = conf.get("archived_ids")
        if gc_fn is not None and isinstance(archived_ids_raw, list) and archived_ids_raw:
            runs_dirs = self._safe_call(self._adapter("runs_dirs"), []) or []
            preserve = set(newly_archived)
            for aid in archived_ids_raw:
                text = str(aid or "").strip()
                if text and self._id_on_disk(text, runs_dirs):
                    preserve.add(text)
            try:
                result = gc_fn(list(archived_ids_raw), sessions=sessions, preserve_ids=preserve, now_ts=now)
            except Exception as exc:
                tick.skipped.append({"phase": "threads", "reason": "gc_archived_failed", "error": str(exc)[:200]})
                result = None
            if isinstance(result, list) and result != list(archived_ids_raw):
                if not budget.try_consume():
                    tick.skipped.append({"phase": "threads", "reason": "budget_exhausted", "detail": "gc_archived_ids"})
                elif dry_run:
                    tick.actions.append({"phase": "threads", "action": "would_compact_archived_ids", "before": len(archived_ids_raw), "after": len(result)})
                else:
                    try:
                        write_config_fn({"archived_ids": result})
                        tick.actions.append({"phase": "threads", "action": "compacted_archived_ids", "before": len(archived_ids_raw), "after": len(result)})
                    except Exception as exc:
                        tick.skipped.append({"phase": "threads", "reason": "write_config_failed", "detail": "gc_archived_ids", "error": str(exc)[:200]})

        # -- 1d. Compact orphan status previews / custom titles. --
        live_forms: set[str] = set()
        for sess in sessions:
            live_forms.update(_session_id_forms(sess))
        runs_dirs_for_ids = self._safe_call(self._adapter("runs_dirs"), []) or []
        for key in ("status_previews", "custom_titles"):
            table = conf.get(key)
            if not isinstance(table, dict) or not table:
                continue
            dead: list[str] = []
            for tid in table:
                text = str(tid)
                if text in live_forms or text in safety.protected_thread_ids:
                    continue
                if self._id_on_disk(text, runs_dirs_for_ids):
                    continue
                dead.append(text)
            if not dead:
                continue
            new_table = dict(table)
            removed = 0
            for tid in dead:
                if not budget.try_consume():
                    tick.skipped.append({"phase": "threads", "reason": "budget_exhausted", "detail": key})
                    break
                new_table.pop(tid, None)
                removed += 1
            if removed:
                if dry_run:
                    tick.actions.append({"phase": "threads", "action": f"would_compact_{key}", "removed": removed, "ids": dead[:removed]})
                else:
                    try:
                        write_config_fn({key: new_table})
                        tick.actions.append({"phase": "threads", "action": f"compacted_{key}", "removed": removed, "ids": dead[:removed]})
                    except Exception as exc:
                        tick.skipped.append({"phase": "threads", "reason": "write_config_failed", "detail": key, "error": str(exc)[:200]})

        # -- 1e. Purge dead entries from in-memory caches (real runs only). --
        prune_fn = self._adapter("prune_memory_caches")
        if prune_fn is not None and not dry_run:
            count = self._safe_call(prune_fn, 0)
            try:
                count = int(count)
            except (TypeError, ValueError):
                count = 0
            if count > 0:
                tick.actions.append({"phase": "threads", "action": "pruned_memory_caches", "count": count})

    # -- phase 2: surfaces -------------------------------------------------------------------

    def _phase_surfaces(self, tick: _Tick) -> None:
        min_age_s = float(tick.cfg["min_surface_age_hours"]) * 3600.0
        # 2a. Councils: terminal + stale get archived; live ones are skipped.
        self._archive_surface_file(
            tick,
            "councils_path",
            "council",
            ("completed", "done", "stopped", "error", "failed"),
            ("running", "active", "in_progress", "pending", "queued", "starting"),
            "active_surface",
            min_age_s,
        )
        # 2b. Tasks: only done tasks get archived.
        self._archive_surface_file(
            tick,
            "tasks_path",
            "task",
            ("done",),
            ("open", "in_progress", "blocked", "todo"),
            "active_task",
            min_age_s,
        )
        # 2c. Finished background-task logs.
        self._prune_task_logs(tick, min_age_s)
        # 2d. Orphaned checkpoint files.
        self._prune_checkpoints(tick, min_age_s)

    def _archive_surface_file(
        self,
        tick: _Tick,
        path_key: str,
        label: str,
        archivable: tuple[str, ...],
        active_statuses: tuple[str, ...],
        active_skip_reason: str,
        min_age_s: float,
    ) -> None:
        raw_path = self._safe_call(self._adapter(path_key), None)
        if raw_path is None:
            return
        try:
            path = pathlib.Path(raw_path)
            if not path.is_file():
                return
        except (OSError, TypeError, ValueError):
            return
        data = _read_json_file(path)
        if data is None:
            tick.skipped.append({"phase": "surfaces", "reason": f"{label}_file_read_failed", "file": path.name})
            return
        records = list(_iter_surface_records(data))
        if not records:
            return
        changed = False
        for rid, rec in records:
            status = str(rec.get("status") or "").strip().lower()
            if bool(rec.get("archived")):
                continue
            if status in active_statuses:
                tick.skipped.append({"phase": "surfaces", "detail": label, "id": rid, "reason": active_skip_reason})
                continue
            if status not in archivable:
                continue
            ts = _record_age_ts(rec)
            if ts is None:
                tick.skipped.append({"phase": "surfaces", "detail": label, "id": rid, "reason": "unknown_age"})
                continue
            if tick.now - ts < min_age_s:
                tick.skipped.append({"phase": "surfaces", "detail": label, "id": rid, "reason": "below_age_threshold"})
                continue
            if not tick.budget.try_consume():
                tick.skipped.append({"phase": "surfaces", "detail": label, "id": rid, "reason": "budget_exhausted"})
                continue
            if tick.dry_run:
                tick.actions.append({"phase": "surfaces", "action": f"would_archive_{label}", "id": rid})
                continue
            rec["archived"] = True
            rec["archived_at"] = _utc_now_iso(tick.now)
            changed = True
            tick.actions.append({"phase": "surfaces", "action": f"archived_{label}", "id": rid})
        if changed:
            if not _atomic_write_json(path, data):
                tick.skipped.append({"phase": "surfaces", "reason": f"{label}_file_write_failed", "file": path.name})

    def _prune_task_logs(self, tick: _Tick, min_age_s: float) -> None:
        raw_dir = self._safe_call(self._adapter("tasks_log_dir"), None)
        if raw_dir is None:
            return
        try:
            log_dir = pathlib.Path(raw_dir)
            if not log_dir.is_dir():
                return
            entries = sorted(log_dir.iterdir())
        except (OSError, TypeError, ValueError):
            return
        active_raw = self._safe_call(self._adapter("active_bg_task_ids"), set())
        if isinstance(active_raw, (set, frozenset, list, tuple)):
            active_ids = {str(x).strip() for x in active_raw if str(x or "").strip()}
        else:
            active_ids = set()
        for path in entries:
            try:
                if not path.name.endswith(".log") or not path.is_file() or path.is_symlink():
                    continue
            except OSError:
                continue
            if is_protected_path(path) or not _is_within_root(path, log_dir):
                continue
            if path.stem in active_ids:
                tick.skipped.append({"phase": "surfaces", "reason": "active_bg_task", "file": path.name})
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if tick.now - mtime < min_age_s:
                tick.skipped.append({"phase": "surfaces", "reason": "below_age_threshold", "file": path.name})
                continue
            if not tick.budget.try_consume():
                tick.skipped.append({"phase": "surfaces", "reason": "budget_exhausted", "file": path.name})
                continue
            if tick.dry_run:
                tick.actions.append({"phase": "surfaces", "action": "would_prune_task_log", "file": path.name})
                continue
            try:
                path.unlink()
                tick.actions.append({"phase": "surfaces", "action": "pruned_task_log", "file": path.name})
            except OSError as exc:
                tick.skipped.append({"phase": "surfaces", "reason": "unlink_failed", "file": path.name, "error": str(exc)[:200]})

    def _prune_checkpoints(self, tick: _Tick, min_age_s: float) -> None:
        raw_dir = self._safe_call(self._adapter("checkpoints_dir"), None)
        if raw_dir is None:
            return
        try:
            ck_dir = pathlib.Path(raw_dir)
            if not ck_dir.is_dir():
                return
            entries = sorted(ck_dir.iterdir())
        except (OSError, TypeError, ValueError):
            return
        keep: set[str] = set()
        for sess in tick.sessions:
            if not bool(sess.get("archived")):
                keep.update(_session_id_forms(sess))
        keep.update(tick.safety.protected_thread_ids)
        runs_dirs = self._safe_call(self._adapter("runs_dirs"), []) or []
        for path in entries:
            try:
                if not path.name.endswith(".json") or not path.is_file() or path.is_symlink():
                    continue
            except OSError:
                continue
            if is_protected_path(path) or not _is_within_root(path, ck_dir):
                continue
            stem = path.stem
            candidates = {stem, stem.replace("_", ":"), stem.replace("-", ":")}
            if candidates & keep:
                continue
            if self._id_on_disk(stem, runs_dirs):
                continue
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if tick.now - mtime < min_age_s:
                tick.skipped.append({"phase": "surfaces", "reason": "below_age_threshold", "file": path.name})
                continue
            if not tick.budget.try_consume():
                tick.skipped.append({"phase": "surfaces", "reason": "budget_exhausted", "file": path.name})
                continue
            if tick.dry_run:
                tick.actions.append({"phase": "surfaces", "action": "would_prune_checkpoint", "file": path.name})
                continue
            try:
                path.unlink()
                tick.actions.append({"phase": "surfaces", "action": "pruned_checkpoint", "file": path.name})
            except OSError as exc:
                tick.skipped.append({"phase": "surfaces", "reason": "unlink_failed", "file": path.name, "error": str(exc)[:200]})

    # -- phase 3: artifacts ------------------------------------------------------------------

    def _phase_artifacts(self, tick: _Tick) -> None:
        min_age_s = float(tick.cfg["min_artifact_age_hours"]) * 3600.0
        now = tick.now
        budget = tick.budget

        def consider(path: pathlib.Path, root: pathlib.Path, do_action: str, would_action: str) -> None:
            try:
                if path.is_symlink() or not path.is_file():
                    return
                mtime = path.stat().st_mtime
            except OSError:
                return
            if is_protected_path(path):
                return
            if not _is_within_root(path, root):
                return
            if now - mtime < min_age_s:
                return
            if not budget.try_consume():
                tick.skipped.append({"phase": "artifacts", "reason": "budget_exhausted", "file": path.name})
                return
            if tick.dry_run:
                tick.actions.append({"phase": "artifacts", "action": would_action, "file": str(path)})
                return
            try:
                path.unlink()
                tick.actions.append({"phase": "artifacts", "action": do_action, "file": str(path)})
            except OSError as exc:
                tick.skipped.append({"phase": "artifacts", "reason": "unlink_failed", "file": path.name, "error": str(exc)[:200]})

        # 3a. Orphaned atomic temp files near the config / run / project stores.
        roots: list[pathlib.Path] = []
        config_dir = self._safe_call(self._adapter("config_dir"), None)
        if config_dir is not None:
            try:
                roots.append(pathlib.Path(config_dir))
            except (TypeError, ValueError):
                pass
        runs_dirs: list[pathlib.Path] = []
        for rd in (self._safe_call(self._adapter("runs_dirs"), []) or []):
            if rd is None:
                continue
            try:
                runs_dirs.append(pathlib.Path(rd))
            except (TypeError, ValueError):
                continue
        roots.extend(runs_dirs)
        projects_dir = self._safe_call(self._adapter("projects_dir"), None)
        if projects_dir is not None:
            try:
                roots.append(pathlib.Path(projects_dir))
            except (TypeError, ValueError):
                pass
        for root in roots:
            for path in _iter_files_depth(root, 1):
                if _is_atomic_temp_name(path.name):
                    consider(path, root, "pruned_temp_file", "would_prune_temp_file")

        # 3b. Orphaned prompt files whose run meta is gone.
        for rd in runs_dirs:
            for path in _iter_files_depth(rd, 1):
                if not path.name.endswith(".prompt.txt"):
                    continue
                stem = path.name[: -len(".prompt.txt")]
                try:
                    if (path.parent / f"{stem}.meta.json").exists():
                        continue
                except OSError:
                    continue
                consider(path, rd, "pruned_orphan_prompt", "would_prune_orphan_prompt")

        # 3c. Scratch files inside registered project workspaces.
        projects = _extract_projects(self._safe_call(self._adapter("load_projects_state"), {}))
        for pid, rec in projects:
            cwd = rec.get("root_cwd") or rec.get("cwd")
            if not cwd:
                continue
            try:
                tmp_dir = pathlib.Path(str(cwd)) / ".wolfepack-tmp"
            except (TypeError, ValueError):
                continue
            try:
                if not tmp_dir.is_dir():
                    continue
                candidates = list(tmp_dir.rglob("*"))
            except OSError:
                continue
            for path in candidates:
                consider(path, tmp_dir, "pruned_workspace_tmp", "would_prune_workspace_tmp")

    # -- phase 4: bead links ------------------------------------------------------------------

    def _phase_beads_links(self, tick: _Tick) -> None:
        min_age_s = float(tick.cfg["min_closed_bead_days"]) * 86400.0
        now = tick.now
        budget = tick.budget
        safety = tick.safety
        links_files = self._find_beads_links_files()
        if not links_files:
            return
        cwd_by_pid: dict[str, str] = {}
        for pid, rec in _extract_projects(self._safe_call(self._adapter("load_projects_state"), {})):
            cwd = rec.get("root_cwd") or rec.get("cwd")
            if pid and cwd:
                cwd_by_pid[pid] = str(cwd)
        for pid, links_path, cwd in links_files:
            data = _read_json_file(links_path)
            if not isinstance(data, dict):
                tick.skipped.append({"phase": "beads_links", "project_id": pid, "reason": "links_file_read_failed"})
                continue
            links = data.get("links")
            if not isinstance(links, dict) or not links:
                continue
            beads = self._beads_for_project(safety, pid, cwd or cwd_by_pid.get(pid))
            if beads is None:
                # Fail-safe: without bead statuses we cannot prove a link is stale.
                tick.skipped.append({"phase": "beads_links", "project_id": pid, "reason": "beads_cli_unavailable"})
                continue
            new_links = dict(links)
            changed = False
            for bead_id, link_rec in list(links.items()):
                bid = str(bead_id)
                if not isinstance(link_rec, dict):
                    continue
                bead = beads.get(bid)
                if not isinstance(bead, dict) or str(bead.get("status") or "").strip().lower() != "closed":
                    tick.skipped.append({"phase": "beads_links", "project_id": pid, "bead_id": bid, "reason": "bead_not_closed"})
                    continue
                tids = [str(t).strip() for t in (link_rec.get("thread_ids") or []) if str(t).strip()]
                beta = link_rec.get("active_beta_id")
                if beta and str(beta).strip():
                    tids.append(str(beta).strip())
                if any(t in safety.active_thread_ids or t in safety.protected_thread_ids for t in tids):
                    tick.skipped.append({"phase": "beads_links", "project_id": pid, "bead_id": bid, "reason": "active_thread_linked"})
                    continue
                newest: float | None = None
                for source in (bead, link_rec):
                    for key in ("closed_at", "updated_at"):
                        val = _parse_ts_epoch(source.get(key))
                        if val is not None and (newest is None or val > newest):
                            newest = val
                if newest is None:
                    tick.skipped.append({"phase": "beads_links", "project_id": pid, "bead_id": bid, "reason": "unknown_age"})
                    continue
                if now - newest < min_age_s:
                    tick.skipped.append({"phase": "beads_links", "project_id": pid, "bead_id": bid, "reason": "below_age_threshold"})
                    continue
                if not budget.try_consume():
                    tick.skipped.append({"phase": "beads_links", "project_id": pid, "bead_id": bid, "reason": "budget_exhausted"})
                    continue
                if tick.dry_run:
                    tick.actions.append({"phase": "beads_links", "action": "would_remove_stale_bead_link", "project_id": pid, "bead_id": bid})
                    continue
                new_links.pop(bid, None)
                changed = True
                tick.actions.append({"phase": "beads_links", "action": "removed_stale_bead_link", "project_id": pid, "bead_id": bid})
            if changed:
                out = dict(data)
                out["links"] = new_links
                out.setdefault("project_id", pid)
                if not _atomic_write_json(links_path, out):
                    tick.skipped.append({"phase": "beads_links", "project_id": pid, "reason": "links_file_write_failed"})

    # -- phase 5: worktrees --------------------------------------------------------------------

    def _phase_worktrees(self, tick: _Tick) -> None:
        cfg = tick.cfg
        now = tick.now
        budget = tick.budget
        safety = tick.safety
        min_age_s = float(cfg["min_worktree_age_hours"]) * 3600.0
        max_wt = int(cfg.get("max_worktrees_per_tick", DEFAULT_JANITOR_CONFIG["max_worktrees_per_tick"]))
        budget_s = float(cfg.get("phase_budget_s", DEFAULT_JANITOR_CONFIG["phase_budget_s"]))
        phase_start = time.monotonic()

        def wt_git_timeout() -> float:
            # Bound the per-worktree read-only git calls (wp-4y0.37): one slow
            # NTFS worktree must not hang the whole phase budget. Repo-level
            # batch lookups and mutating calls (worktree remove / prune) keep
            # the generous default timeout.
            if budget_s <= 0:
                return 4.0
            remaining = budget_s - (time.monotonic() - phase_start)
            return min(4.0, max(0.5, remaining))

        total_worktrees = 0
        inspected_count = 0
        skipped_fast_count = 0
        prunable_count = 0
        truncated = False
        truncated_reason: str | None = None

        roots: dict[str, pathlib.Path] = {}
        for pid, rec in _extract_projects(self._safe_call(self._adapter("load_projects_state"), {})):
            cwd = rec.get("root_cwd") or rec.get("cwd")
            if not cwd:
                continue
            try:
                path = pathlib.Path(str(cwd))
            except (TypeError, ValueError):
                continue
            key = _norm_cwd_key(path)
            if key:
                roots.setdefault(key, path)

        # Persisted rotating cursors (wp-4y0.37): resume where the previous
        # tick stopped so a large backlog drains across ticks instead of
        # restarting at index 0 every sweep.
        cursor_state = self._read_worktree_cursor_state()
        saved_cursors: dict[str, int] = cursor_state.get("worktrees_cursor") or {}
        saved_root_cursor = int(cursor_state.get("worktrees_root_cursor", 0) or 0)

        root_items = sorted(roots.items(), key=lambda kv: kv[0])
        rc_start = saved_root_cursor % len(root_items) if root_items else 0
        ordered_roots = root_items[rc_start:] + root_items[:rc_start] if root_items else []

        next_cursors: dict[str, int] = {}
        trunc_pos: int | None = None
        cursor_start_last: int | None = None
        cursor_next_last: int | None = None

        for root_pos, (root_key, root) in enumerate(ordered_roots):
            try:
                if not root.is_dir():
                    continue
            except OSError:
                continue
            listing = self._git(["worktree", "list", "--porcelain"], root)
            if listing is None or getattr(listing, "returncode", 1) != 0:
                continue
            entries = _parse_worktree_porcelain(getattr(listing, "stdout", "") or "")
            candidates: list[tuple[pathlib.Path, dict[str, Any], str, Any, dict[str, Any]]] = []
            for index, entry in enumerate(entries):
                wt_raw = entry.get("path") or ""
                if not wt_raw:
                    continue
                try:
                    wt_path = pathlib.Path(str(wt_raw))
                except (TypeError, ValueError):
                    continue
                if index == 0 or _norm_cwd_key(wt_path) == root_key:
                    continue  # Primary worktree.
                if entry.get("bare"):
                    continue
                branch = str(entry.get("branch") or "")
                if entry.get("detached") and not branch:
                    continue
                head = entry.get("head")
                report = {"path": str(wt_path), "branch": branch or None}
                candidates.append((wt_path, entry, branch, head, report))

            total_worktrees += len(candidates)
            if not candidates:
                continue

            # Hoist repo-level merged/timestamp lookups ONCE per repo (a few
            # fast root git calls) so per-worktree merge/age decisions below
            # need zero subprocesses (wp-4y0.37). Deduplicate main/origin/main
            # by target SHA and fetch merged branch names + committer dates in
            # a single ``for-each-ref --merged=<ref>`` call per unique ref so
            # repos with thousands of unmerged branches don't blow phase_budget_s.
            repo_main_refs: tuple[str, ...] = _MAIN_REFS
            refs_cp = self._git(
                [
                    "for-each-ref",
                    "--format=%(refname:short)\t%(objectname)",
                    "refs/heads/main",
                    "refs/heads/master",
                    "refs/remotes/origin/main",
                    "refs/remotes/origin/master",
                ],
                root,
            )
            if refs_cp is not None and getattr(refs_cp, "returncode", 1) == 0:
                found_refs: list[str] = []
                seen_shas: set[str] = set()
                for raw_line in (getattr(refs_cp, "stdout", "") or "").splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    if "\t" in line:
                        rname, rsha = line.split("\t", 1)
                        rname = rname.strip()
                        rsha = rsha.strip()
                        if not rname:
                            continue
                        if rsha and rsha in seen_shas:
                            continue
                        if rsha:
                            seen_shas.add(rsha)
                        found_refs.append(rname)
                    else:
                        found_refs.append(line)
                if found_refs:
                    repo_main_refs = tuple(found_refs)
            repo_merged_branches: set[str] | None = None
            merged_set: set[str] = set()
            repo_branch_ts: dict[str, float] = {}
            any_merged_ok = False
            for ref in repo_main_refs:
                mr_cp = self._git(
                    [
                        "for-each-ref",
                        f"--merged={ref}",
                        "--format=%(refname:short)\t%(committerdate:unix)",
                        "refs/heads/",
                    ],
                    root,
                )
                if mr_cp is not None and getattr(mr_cp, "returncode", 1) == 0:
                    any_merged_ok = True
                    for line in (getattr(mr_cp, "stdout", "") or "").splitlines():
                        if not line.strip():
                            continue
                        if "\t" in line:
                            bname, raw_ts = line.split("\t", 1)
                            bname = bname.strip()
                            if not bname:
                                continue
                            merged_set.add(bname)
                            try:
                                val_ts = float(raw_ts.strip())
                            except ValueError:
                                val_ts = None
                            if val_ts is not None and _is_finite(val_ts):
                                repo_branch_ts[bname] = val_ts
                        else:
                            bname = line.strip()
                            if bname:
                                merged_set.add(bname)
            if any_merged_ok:
                repo_merged_branches = merged_set

            # Rotate this repo's candidates from the persisted cursor.
            start = int(saved_cursors.get(root_key, 0) or 0) % len(candidates)
            ordered = candidates[start:]
            cursor_start_last = start
            repo_consumed = 0
            repo_truncated = False
            repo_prunable = 0

            for wt_path, entry, branch, head, report in ordered:
                def skip(reason: str, **extra: Any) -> None:
                    tick.skipped.append({"phase": "worktrees", "reason": reason, **report, **extra})

                # Zero-subprocess fast-paths: bound session CWDs always win first
                # (so a bound worktree with broken admin metadata is never pruned).
                if _norm_cwd_key(wt_path) in safety.bound_cwds:
                    skip("worktree_bound_to_session")
                    skipped_fast_count += 1
                    repo_consumed += 1
                    continue
                if entry.get("prunable"):
                    repo_prunable += 1
                    prunable_count += 1
                    skip("worktree_prunable")
                    skipped_fast_count += 1
                    repo_consumed += 1
                    continue
                if entry.get("locked"):
                    skip("worktree_locked")
                    skipped_fast_count += 1
                    repo_consumed += 1
                    continue
                try:
                    wt_exists = wt_path.is_dir()
                except OSError:
                    wt_exists = False
                if not wt_exists:
                    repo_prunable += 1
                    prunable_count += 1
                    skip("worktree_missing")
                    skipped_fast_count += 1
                    repo_consumed += 1
                    continue
                if not head:
                    skip("unknown_head")
                    skipped_fast_count += 1
                    repo_consumed += 1
                    continue

                # Zero-subprocess merge/age fast-skip (wp-4y0.37): when the
                # repo-level merged set is known, unmerged worktrees are
                # skipped without spawning git status; too-young ones likewise
                # (branch timestamp, else directory mtime). Neither burns
                # inspected_count nor wall-clock budget.
                if repo_merged_branches is not None and branch:
                    if branch not in repo_merged_branches:
                        skip("worktree_unmerged")
                        skipped_fast_count += 1
                        repo_consumed += 1
                        continue
                    fast_ts = repo_branch_ts.get(branch)
                    if fast_ts is None:
                        try:
                            fast_ts = wt_path.stat().st_mtime
                        except OSError:
                            fast_ts = None
                    if fast_ts is not None and (now - fast_ts) < min_age_s:
                        skip("below_age_threshold")
                        skipped_fast_count += 1
                        repo_consumed += 1
                        continue

                # Bound per-tick inspection count and wall-clock time before spawning git.
                if inspected_count >= max_wt:
                    truncated = True
                    repo_truncated = True
                    truncated_reason = "max_worktrees_per_tick"
                    skip("worktree_inspection_cap")
                    break
                if (
                    budget_s > 0
                    and (inspected_count > 0 or repo_consumed > 0)
                    and (time.monotonic() - phase_start) >= budget_s
                ):
                    truncated = True
                    repo_truncated = True
                    truncated_reason = "phase_budget_s"
                    skip("worktree_phase_budget_exceeded")
                    break

                inspected_count += 1
                cp = self._git(["status", "--porcelain"], wt_path, timeout=wt_git_timeout())
                if cp is None or getattr(cp, "returncode", 1) != 0:
                    skip("dirty_check_failed")
                    repo_consumed += 1
                    continue
                if (getattr(cp, "stdout", "") or "").strip():
                    skip("worktree_dirty")
                    repo_consumed += 1
                    continue

                if repo_merged_branches is not None and branch:
                    merged = branch in repo_merged_branches
                else:
                    merged = False
                    for ref in repo_main_refs:
                        check = self._git(
                            ["merge-base", "--is-ancestor", str(head), ref],
                            wt_path,
                            timeout=wt_git_timeout(),
                        )
                        if check is not None and getattr(check, "returncode", 1) == 0:
                            merged = True
                            break
                if not merged:
                    skip("worktree_unmerged")
                    repo_consumed += 1
                    continue

                commit_ts: float | None = repo_branch_ts.get(branch) if branch else None
                if commit_ts is None:
                    log = self._git(["log", "-1", "--format=%ct", str(head)], wt_path, timeout=wt_git_timeout())
                    if log is not None and getattr(log, "returncode", 1) == 0:
                        try:
                            commit_ts = float((getattr(log, "stdout", "") or "").strip())
                        except ValueError:
                            commit_ts = None
                dir_ts: float | None = None
                try:
                    dir_ts = wt_path.stat().st_mtime
                except OSError:
                    dir_ts = None
                ts = commit_ts if commit_ts is not None else dir_ts
                if ts is None:
                    skip("unknown_age")
                    repo_consumed += 1
                    continue
                age_s = now - ts
                if age_s < min_age_s:
                    skip("below_age_threshold")
                    repo_consumed += 1
                    continue
                tick.worktrees_report.append({**report, "head": head, "merged": True, "dirty": False, "age_hours": round(age_s / 3600.0, 1)})
                repo_consumed += 1
                if not cfg["prune_merged_worktrees"]:
                    skip("report_only_default")
                    continue
                if not budget.try_consume():
                    skip("budget_exhausted")
                    continue
                if tick.dry_run:
                    tick.actions.append({"phase": "worktrees", "action": "would_remove_worktree", **report})
                    continue
                removed = self._git(["worktree", "remove", str(wt_path)], root)
                if removed is not None and getattr(removed, "returncode", 1) == 0:
                    tick.actions.append({"phase": "worktrees", "action": "removed_worktree", **report})
                else:
                    err = ""
                    if removed is not None:
                        err = (getattr(removed, "stderr", "") or "").strip()[:200]
                    tick.actions.append({"phase": "worktrees", "action": "worktree_remove_failed", "error": err or "git_runner_failed", **report})

            # Persist the rotating cursor for this repo: save the resume index
            # when the tick truncated here, reset to 0 on clean completion.
            if repo_truncated:
                cursor_next = (start + repo_consumed) % len(candidates)
                next_cursors[root_key] = cursor_next
            else:
                cursor_next = 0
            cursor_next_last = cursor_next

            # Prunable / missing ghost entries (wp-4y0.37): clean stale worktree
            # metadata once per repo when pruning is enabled. ``git worktree
            # prune`` only removes metadata for already-deleted directories, so
            # it never touches bound CWDs.
            if repo_prunable > 0 and cfg["prune_merged_worktrees"]:
                if tick.dry_run:
                    tick.actions.append(
                        {"phase": "worktrees", "action": "would_prune_worktree_metadata", "root": str(root)}
                    )
                elif budget.try_consume():
                    pr_cp = self._git(["worktree", "prune"], root)
                    if pr_cp is not None and getattr(pr_cp, "returncode", 1) == 0:
                        tick.actions.append(
                            {"phase": "worktrees", "action": "pruned_worktree_metadata", "root": str(root)}
                        )
                    else:
                        err = ""
                        if pr_cp is not None:
                            err = (getattr(pr_cp, "stderr", "") or "").strip()[:200]
                        tick.actions.append(
                            {
                                "phase": "worktrees",
                                "action": "worktree_prune_failed",
                                "error": err or "git_runner_failed",
                                "root": str(root),
                            }
                        )

            if truncated:
                trunc_pos = root_pos
                break

        # Rotate the repo order too: give the repo after the one that truncated
        # first turn next; reset to 0 on clean completion.
        root_cursor_next = ((trunc_pos + 1) % len(ordered_roots)) if trunc_pos is not None and ordered_roots else 0
        if ordered_roots:
            self._write_worktree_cursor_state(next_cursors, root_cursor_next)

        tick.worktrees_stats = {
            "total_worktrees": total_worktrees,
            "inspected_count": inspected_count,
            "skipped_fast_count": skipped_fast_count,
            "prunable_count": prunable_count,
            "truncated": truncated,
            "truncated_reason": truncated_reason,
            "cursor_start": cursor_start_last,
            "cursor_next": cursor_next_last,
        }

    # -- phase 6: initiatives hygiene audit (read-only) ----------------------------------------

    def _load_beads_for_audit(
        self, safety: SafetyContext, pid: str, cwd: Any
    ) -> dict[str, dict[str, Any]] | None:
        """Load project beads read-only for the initiatives audit; None if unavailable."""
        if not cwd:
            return None
        if self._adapter("list_beads_for_project") is not None:
            return self._beads_for_project(safety, pid, cwd)
        custom_loader = self._adapter("beads_loader")
        if custom_loader is not None:
            raw = self._safe_call(custom_loader, None, cwd)
            return _normalize_beads_map(raw)
        # Fallback to sibling beads_store only when the project actually has a
        # .beads/ directory so projects without Beads skip cleanly with zero
        # subprocess overhead.
        try:
            beads_dir = pathlib.Path(str(cwd)) / ".beads"
            if not beads_dir.is_dir():
                return None
        except (OSError, TypeError, ValueError):
            return None
        if _beads_store is None:
            return None
        try:
            client = _beads_store.BeadsClient(allowed_roots=[str(cwd)])
            res = client.list_beads(cwd)
            if isinstance(res, dict) and res.get("ok"):
                return _normalize_beads_map(res.get("beads"))
        except Exception:
            return None
        return None

    def _phase_initiatives(self, tick: _Tick) -> None:
        """Read-only hygiene audit over project Beads & Initiatives (wp-4y0.2).

        Runs on every tick (both ``dry_run=True`` and live runs) without
        mutating Beads or consuming ``tick.budget``. Flags orphaned non-epic
        Beads and drifted Initiative statuses with bounded sample lists.
        """
        projects = _extract_projects(self._safe_call(self._adapter("load_projects_state"), {}))
        checked_projects = 0
        skipped_projects = 0
        orphaned_total = 0
        drifted_total = 0
        orphaned_samples: list[dict[str, Any]] = []
        drifted_samples: list[dict[str, Any]] = []
        samples_truncated = False
        seen_cwds: set[str] = set()

        for pid, rec in projects:
            cwd = rec.get("root_cwd") or rec.get("cwd")
            if not cwd:
                skipped_projects += 1
                continue
            cwd_key = _norm_cwd_key(cwd)
            if cwd_key and cwd_key in seen_cwds:
                continue
            if cwd_key:
                seen_cwds.add(cwd_key)
            pid_key = pid or str(rec.get("slug") or rec.get("name") or cwd_key or "project")
            beads = self._load_beads_for_audit(tick.safety, pid_key, cwd)
            if beads is None:
                skipped_projects += 1
                continue
            checked_projects += 1
            res = audit_project_initiatives(beads, project_id=pid_key)
            proj_orphans = res["orphaned_beads"]
            proj_drifted = res["drifted_initiatives"]
            orphaned_total += len(proj_orphans)
            drifted_total += len(proj_drifted)
            rem_orphans = MAX_INITIATIVE_AUDIT_SAMPLES - len(orphaned_samples)
            if rem_orphans > 0:
                orphaned_samples.extend(proj_orphans[:rem_orphans])
            if len(proj_orphans) > max(0, rem_orphans):
                samples_truncated = True
            rem_drifted = MAX_INITIATIVE_AUDIT_SAMPLES - len(drifted_samples)
            if rem_drifted > 0:
                drifted_samples.extend(proj_drifted[:rem_drifted])
            if len(proj_drifted) > max(0, rem_drifted):
                samples_truncated = True

        tick.initiatives_report = {
            "checked_projects": checked_projects,
            "skipped_projects": skipped_projects,
            "orphaned_beads_count": orphaned_total,
            "drifted_initiatives_count": drifted_total,
            "orphaned_beads": orphaned_samples,
            "drifted_initiatives": drifted_samples,
            "samples_truncated": samples_truncated,
            "read_only": True,
        }

    # -- phase 7: dead-parent agy orphan reaper -------------------------------------------

    def _phase_agy_orphan_reaper(self, tick: _Tick) -> None:
        fn = self._adapter("sweep_agy_orphans")
        if fn is None:
            tick.agy_orphan_reaper_report["skipped"] = True
            tick.agy_orphan_reaper_report["reason"] = "adapter_unavailable"
            return
        remaining = max(0, tick.budget.limit - tick.budget.used)
        try:
            try:
                raw = fn(dry_run=tick.dry_run, max_reaps=remaining)
            except TypeError:
                raw = fn(dry_run=tick.dry_run)
        except Exception as exc:
            tick.agy_orphan_reaper_report["ok"] = False
            tick.agy_orphan_reaper_report["errors"] = [f"{type(exc).__name__}: {exc}"]
            return
        if not isinstance(raw, dict):
            tick.agy_orphan_reaper_report["ok"] = False
            tick.agy_orphan_reaper_report["errors"] = ["invalid_reaper_result"]
            return
        reaped_pids = list(raw.get("reaped_pids") or ())
        errors = list(raw.get("errors") or ())
        report: dict[str, Any] = {
            "ok": bool(raw.get("ok", len(errors) == 0)),
            "dry_run": bool(raw.get("dry_run", tick.dry_run)),
            "scanned": int(raw.get("scanned") or 0),
            "orphans_found": int(raw.get("orphans_found") or 0),
            "orphans_reaped": int(raw.get("orphans_reaped") or 0),
            "skipped_live_parent": int(raw.get("skipped_live_parent") or 0),
            "skipped_too_young": int(raw.get("skipped_too_young") or 0),
            "skipped_protected": int(raw.get("skipped_protected") or 0),
            "reclaimed_mb": round(float(raw.get("reclaimed_mb") or 0.0), 2),
            "reaped_pids": reaped_pids,
            "errors": errors,
        }
        tick.agy_orphan_reaper_report = report
        if tick.dry_run and report["orphans_found"] > 0:
            for _ in range(report["orphans_found"]):
                if not tick.budget.try_consume():
                    break
            tick.actions.append({
                "phase": "agy_orphan_reaper",
                "action": "would_reap_agy_orphans",
                "dry_run": True,
                "scanned": report["scanned"],
                "orphans_found": report["orphans_found"],
            })
        elif not tick.dry_run and report["orphans_reaped"] > 0:
            for _ in range(report["orphans_reaped"]):
                if not tick.budget.try_consume():
                    break
            if report["orphans_found"] > report["orphans_reaped"] and remaining <= report["orphans_reaped"]:
                tick.budget.truncated = True
            tick.actions.append({
                "phase": "agy_orphan_reaper",
                "action": "reaped_agy_orphans",
                "dry_run": False,
                "scanned": report["scanned"],
                "orphans_reaped": report["orphans_reaped"],
                "reaped_pids": reaped_pids,
                "reclaimed_mb": report["reclaimed_mb"],
            })
        elif not tick.dry_run and report["orphans_found"] > 0 and remaining == 0:
            tick.budget.truncated = True

    # -- phase 7: leaked / non-user projects (wp-4y0.31) --------------------------------

    def _phase_leaked_projects(self, tick: _Tick) -> None:
        """Wipe leaked non-user projects (temp/test cwds, ``api``/``test``/``system``
        origins) from the index and the per-project manifest.

        Guardrails — a project is never pruned when ANY of these hold:

        1. ``origin == "user"`` — human-created projects are absolutely protected,
           even when their cwd looks temp. A missing origin is treated as ``user``
           (fail-safe protect).
        2. A live/protected session or thread is attached to the project
           (``project_id`` on a session, or the index ``thread_projects`` map).
        3. The project's — or one of its Packs' — Lead seat matches a non-archived
           session (the safety context protects every Lead Alpha seat).
        4. ``root_cwd`` is empty and origin is ``user`` (subsumed by guardrail 1;
           a non-user origin with an empty cwd is a leaked record, prune candidate).
        5. ``root_cwd`` is a real, non-temp directory on disk and origin is not
           ``test`` — a live checkout is not a leak.

        Deletion goes through the injected ``delete_project`` adapter (in
        production ``projects.delete_project``: manifest-first, so the record
        cannot resurrect from a stale manifest). Without the adapter, live mode
        reports and skips instead of deleting; dry run never needs it.
        """
        report = tick.leaked_projects_report
        cfg = tick.cfg
        enabled = bool(
            cfg.get("prune_non_user_projects", DEFAULT_JANITOR_CONFIG["prune_non_user_projects"])
        )
        report["enabled"] = enabled
        if not enabled:
            return
        budget_s = float(cfg.get("phase_budget_s", DEFAULT_JANITOR_CONFIG["phase_budget_s"]))
        phase_start = time.monotonic()

        state = self._safe_call(self._adapter("load_projects_state"), {})
        projects = _extract_projects(state)
        thread_projects: dict[str, str] = {}
        raw_map = state.get("thread_projects") if isinstance(state, dict) else None
        if isinstance(raw_map, dict):
            for tid, mapped in raw_map.items():
                clean_tid = str(tid or "").strip()
                clean_pid = str(mapped or "").strip()
                if clean_tid and clean_pid:
                    thread_projects[clean_tid] = clean_pid
        sessions = [s for s in (tick.sessions or []) if isinstance(s, dict)]
        safety = tick.safety
        delete_fn = self._adapter("delete_project")

        for pid, rec in projects:
            if budget_s > 0 and (time.monotonic() - phase_start) >= budget_s:
                report["truncated"] = True
                report["truncated_reason"] = report["truncated_reason"] or "phase_budget_s"
                tick.skipped.append(
                    {
                        "phase": "leaked_projects",
                        "project_id": pid,
                        "reason": "project_phase_budget_exceeded",
                    }
                )
                break
            report["checked"] += 1
            # Fail-safe: a record without provenance is treated as user-created.
            origin = str(rec.get("origin") or "").strip().lower() or "user"
            cwd = str(rec.get("root_cwd") or rec.get("cwd") or "").strip()
            name = str(rec.get("name") or rec.get("slug") or pid)

            def skip(reason: str) -> None:
                tick.skipped.append(
                    {
                        "phase": "leaked_projects",
                        "project_id": pid,
                        "name": name,
                        "origin": origin,
                        "root_cwd": cwd,
                        "reason": reason,
                    }
                )

            # Guardrail 1: user projects are absolutely protected.
            if origin == "user":
                report["skipped_protected"] += 1
                skip("user_project_protected")
                continue
            # Guardrail 2: a live/protected session or thread is attached.
            if _project_thread_attached_live(pid, thread_projects, sessions, safety):
                report["skipped_protected"] += 1
                skip("project_thread_active")
                continue
            # Guardrail 3: the project or one of its Packs leads a live seat.
            if _project_lead_seat_live(rec, sessions):
                report["skipped_protected"] += 1
                skip("project_lead_seat_live")
                continue
            # Guardrails 4+5 and the prune eligibility reason.
            if not cwd:
                reason = "missing_cwd"
            elif _is_temp_or_test_cwd(cwd):
                reason = "temp_test_cwd"
            elif origin == "test":
                # ``test`` origin is prunable even when its cwd looks real.
                reason = "test_origin"
            else:
                try:
                    cwd_exists = pathlib.Path(cwd).is_dir()
                except (OSError, ValueError):
                    cwd_exists = False
                if cwd_exists:
                    # Guardrail 5: a real non-temp checkout is not a leak.
                    report["skipped_protected"] += 1
                    skip("project_cwd_real_directory")
                    continue
                reason = f"{origin}_origin_cwd_gone"

            if not tick.dry_run and delete_fn is None:
                skip("delete_adapter_unavailable")
                continue
            if not tick.budget.try_consume():
                report["truncated"] = True
                report["truncated_reason"] = report["truncated_reason"] or "max_items_per_tick"
                skip("budget_exhausted")
                continue
            if tick.dry_run:
                report["would_prune"] += 1
                tick.actions.append(
                    {
                        "phase": "leaked_projects",
                        "action": "would_prune_project",
                        "kind": "would_prune_project",
                        "dry_run": True,
                        "target": pid,
                        "project_id": pid,
                        "name": name,
                        "root_cwd": cwd,
                        "origin": origin,
                        "reason": reason,
                    }
                )
                continue
            try:
                delete_fn(pid)
            except Exception as exc:
                report["errors"].append(f"{pid}: {type(exc).__name__}: {exc}")
                skip("delete_project_failed")
                continue
            report["pruned"] += 1
            tick.actions.append(
                {
                    "phase": "leaked_projects",
                    "action": "prune_non_user_project",
                    "kind": "prune_non_user_project",
                    "dry_run": False,
                    "target": pid,
                    "project_id": pid,
                    "name": name,
                    "root_cwd": cwd,
                    "origin": origin,
                    "reason": reason,
                }
            )

    # -- phase 9: orphan avatars (wp-4y0.76) -----------------------------------------

    def _active_avatar_handles(self, ap_mod: Any) -> set[str] | None:
        """Handles whose avatars must never be pruned, or ``None`` when the
        roster cannot be resolved (the phase then skips ALL handle-based rules).

        Active = the Human owner handle + every council roster Alpha + every
        project lead/pack/domain seat found in the projects state (best effort:
        the adapter may be absent).

        The roster is read STRICTLY READ-ONLY from ``council.ALPHAS_PATH``:
        ``council.list_alphas()`` must never be called here because it seeds and
        rewrites ``wolfeden-alphas.json`` when the file is missing — a janitor
        tick must never create or overwrite live roster state (wp-4y0.76
        review). A missing, empty, symlinked or unparseable roster file, or a
        roster yielding zero valid handles, yields ``None`` so a transient read
        error (or a roster that collapsed to just the Human handle) can never
        wipe valid Alpha avatars.
        """
        handles: set[str] = {str(ap_mod.HUMAN_AVATAR_HANDLE).strip().lower()}
        try:
            import council as council_mod  # noqa: PLC0415 - lazy, mirrors avatar_routes
        except ImportError:
            return None
        try:
            alphas_path = pathlib.Path(str(council_mod.ALPHAS_PATH))
        except Exception:
            return None
        try:
            if not alphas_path.is_file() or alphas_path.is_symlink():
                # Missing (never seed it!) or a link this sweep must not follow.
                return None
            raw = alphas_path.read_text(encoding="utf-8")
        except OSError:
            return None
        if not raw.strip():
            return None  # empty file: fail safe, do not create the roster
        try:
            roster = json.loads(raw)
        except ValueError:
            return None  # malformed JSON: fail safe, leave the file untouched
        if not isinstance(roster, list):
            return None
        extracted = 0
        for rec in roster:
            if isinstance(rec, dict):
                handle = str(rec.get("handle") or "").strip().lower()
                if handle:
                    handles.add(handle)
                    extracted += 1
        if extracted == 0:
            # Zero usable handles must not collapse the set to {"human"} and
            # wipe every Alpha avatar (wp-4y0.76 review).
            return None
        # Project lead/pack/domain seats are best effort: no adapter -> no extras.
        try:
            state = self._safe_call(self._adapter("load_projects_state"), {})
            for _pid, prec in _extract_projects(state):
                handles.update(_project_seat_handles(prec))
        except Exception:
            pass
        return handles

    def _phase_orphan_avatars(self, tick: _Tick) -> None:
        """Prune orphaned Alpha portraits and stale render temp files from the
        avatars cache directory (wp-4y0.76).

        The directory (``avatar_pipeline.get_avatars_dir()``, honouring
        ``WOLFEPACK_AVATARS_DIR``) holds ``<handle>.webp`` + ``<handle>.meta.json``
        pairs plus pipeline temp files (``.avatar-*.webp.tmp``,
        ``.avatar-meta-*.json``). Three categories are cleaned:

        1. **stale temps** — crash leftovers older than
           ``min_avatar_tmp_age_hours`` (roster-independent, age-gated);
        2. **orphaned handle files** — ``<handle>.webp`` / ``<handle>.meta.json``
           whose handle belongs to no active Alpha (Human + council roster +
           project lead/alpha seats);
        3. **dangling sidecars** — an *active* handle's ``.meta.json`` with no
           matching ``.webp`` (``delete_avatar`` unlinks the portrait first, so a
           crash in between leaves the sidecar behind; the portrait is already
           gone, so the sidecar is garbage).

        Fail-safe rules — the pass never deletes on doubt:

        1. When the roster cannot be resolved (council import failure, a
           missing/empty/symlinked/unparseable ``wolfeden-alphas.json``, a
           roster with zero valid handles, or a read exception) the
           handle-based rules are skipped entirely: a valid avatar must never
           be wiped because a read failed. The roster file is read strictly
           read-only — this phase never creates or overwrites it. Stale temps
           are still pruned (they are age-gated and roster-independent).
        2. Active handles are never touched — neither their ``.webp`` nor their
           paired sidecar. Files whose stem is not a valid handle slug are left
           untouched as well.
        3. Symlinks are counted and skipped, never followed or deleted: a
           symlinked avatars directory refuses the whole pass, a symlinked
           entry never has its paired sidecar classified as dangling, and
           every file is re-checked for symlink status immediately before
           unlink.
        4. Every candidate is re-verified to live inside the avatars directory
           immediately before unlink.
        5. ``dry_run`` records planned deletions (``*_would_delete`` counters and
           ``items``) and unlinks nothing.

        ``orphan_avatars_found`` / ``orphan_avatars_deleted`` count category-2
        files, ``dangling_meta_*`` category 3, ``stale_avatar_temps_*`` category
        1. Deletion respects ``max_items_per_tick`` (``TickBudget.try_consume``
        per item, in dry run too, mirroring the leaked-projects phase) and
        ``phase_budget_s`` wall-clock truncation.
        """
        report = tick.orphan_avatars_report
        cfg = tick.cfg
        enabled = bool(
            cfg.get("prune_orphan_avatars", DEFAULT_JANITOR_CONFIG["prune_orphan_avatars"])
        )
        report["enabled"] = enabled
        if not enabled:
            return
        try:
            import avatar_pipeline as ap_mod  # noqa: PLC0415 - lazy, keeps janitor import-light
        except ImportError:
            report["errors"].append("avatar_pipeline_unavailable")
            return
        try:
            avatars_dir = ap_mod.get_avatars_dir()
        except OSError as exc:
            report["errors"].append(f"{type(exc).__name__}: {exc}")
            return
        # Refuse a symlinked avatars directory outright (mirrors
        # avatar_pipeline._ensure_safe_avatar_target): the sweep must never
        # follow a link out of the cache root and prune whatever it points at
        # (wp-4y0.76 review).
        try:
            if avatars_dir.is_symlink():
                report["errors"].append("avatars_dir_is_symlink: refusing to prune")
                return
        except OSError as exc:
            report["errors"].append(f"avatars_dir_symlink_check: {type(exc).__name__}: {exc}")
            return
        try:
            entries = sorted(avatars_dir.iterdir())
        except FileNotFoundError:
            return  # no avatars directory yet — nothing to clean
        except OSError as exc:
            report["errors"].append(f"{type(exc).__name__}: {exc}")
            return

        active = self._active_avatar_handles(ap_mod)
        report["roster_resolved"] = active is not None
        if active is not None:
            report["active_handles"] = sorted(active)
        min_age_s = float(
            cfg.get(
                "min_avatar_tmp_age_hours",
                DEFAULT_JANITOR_CONFIG["min_avatar_tmp_age_hours"],
            )
        ) * 3600.0
        budget_s = float(cfg.get("phase_budget_s", DEFAULT_JANITOR_CONFIG["phase_budget_s"]))
        phase_start = time.monotonic()

        # --- inventory -----------------------------------------------------------
        # candidate rows: (path, kind, handle, reason, age_hours)
        candidates: list[tuple[pathlib.Path, str, str | None, str, float]] = []
        webp_by_handle: dict[str, pathlib.Path] = {}
        meta_by_handle: dict[str, pathlib.Path] = {}
        # Stems whose portrait or sidecar was skipped (symlink / unreadable):
        # the paired sidecar must never be classified as dangling (wp-4y0.76
        # review) — the "missing" portrait may simply be a link this sweep
        # refused to touch, not a half-deleted leftover.
        skipped_stems: set[str] = set()
        for entry in entries:
            name = entry.name
            lowered_name = name.lower()
            stem: str | None = None
            if lowered_name.endswith(".webp"):
                stem = name[: -len(".webp")]
            elif lowered_name.endswith(".meta.json"):
                stem = name[: -len(".meta.json")]
            try:
                if entry.is_symlink():
                    report["skipped_symlinks"] += 1
                    if stem:
                        # Lowercased: a normalized handle is always the stem's
                        # lowercased form, so the pairing stays exact.
                        skipped_stems.add(stem.lower())
                    continue
                if not entry.is_file():
                    continue
                report["scanned"] += 1
            except OSError:
                if stem:
                    skipped_stems.add(stem.lower())
                continue
            if name.lower() in PROTECTED_FILENAMES:
                continue
            if _is_avatar_tmp_name(name):
                # Age-gated stale temp: roster-independent.
                try:
                    mtime = entry.stat().st_mtime
                except OSError:
                    continue
                age_s = max(0.0, tick.now - mtime)
                if age_s < min_age_s:
                    continue
                candidates.append((entry, "stale_temp", None, "stale_tmp_file", age_s / 3600.0))
                continue
            if stem is None:
                continue  # not an avatar file shape — leave it untouched
            try:
                handle = ap_mod.normalize_handle(stem)
            except Exception:
                continue  # invalid handle slug — never classify, never delete
            if lowered_name.endswith(".webp"):
                webp_by_handle[handle] = entry
            else:
                meta_by_handle[handle] = entry

        # --- handle-based rules (skipped entirely when the roster is unresolved) ---
        if active is not None:
            for handle, path in sorted(webp_by_handle.items()):
                if handle in active:
                    continue
                candidates.append((path, "orphan_handle_file", handle, "orphan_handle_webp", 0.0))
            for handle, path in sorted(meta_by_handle.items()):
                if handle in active:
                    if handle not in webp_by_handle and handle not in skipped_stems:
                        # Active handle, sidecar without portrait: a half-deleted
                        # leftover (category 3). The portrait is already gone.
                        # A portrait skipped as a symlink/unreadable is NOT gone
                        # — the sweep refused to touch it (wp-4y0.76 review), so
                        # its sidecar must survive too.
                        candidates.append(
                            (path, "dangling_meta", handle, "dangling_meta_no_webp", 0.0)
                        )
                    continue
                candidates.append((path, "orphan_handle_file", handle, "orphan_handle_meta", 0.0))

        candidates.sort(key=lambda row: (_AVATAR_CLEANUP_KIND_ORDER.get(row[1], 9), row[0].name))

        # --- act (or plan, in dry run) --------------------------------------------
        for path, kind, handle, reason, age_hours in candidates:
            if budget_s > 0 and (time.monotonic() - phase_start) >= budget_s:
                report["truncated"] = True
                report["truncated_reason"] = report["truncated_reason"] or "phase_budget_s"
                tick.skipped.append(
                    {
                        "phase": "orphan_avatars",
                        "target": path.name,
                        "reason": "phase_budget_exceeded",
                    }
                )
                break
            if kind == "stale_temp":
                report["stale_avatar_temps_found"] += 1
            elif kind == "orphan_handle_file":
                report["orphan_avatars_found"] += 1
            else:
                report["dangling_meta_found"] += 1
            if not tick.budget.try_consume():
                report["truncated"] = True
                report["truncated_reason"] = report["truncated_reason"] or "max_items_per_tick"
                tick.skipped.append(
                    {
                        "phase": "orphan_avatars",
                        "target": path.name,
                        "reason": "budget_exhausted",
                    }
                )
                break
            if not _is_within_root(path, avatars_dir):
                report["errors"].append(f"{path.name}: containment_check_failed")
                continue
            item: dict[str, Any] = {
                "phase": "orphan_avatars",
                "name": path.name,
                "kind": kind,
                "handle": handle,
                "reason": reason,
                "age_hours": round(age_hours, 3),
                "dry_run": tick.dry_run,
            }
            if tick.dry_run:
                if kind == "stale_temp":
                    report["stale_avatar_temps_would_delete"] += 1
                elif kind == "orphan_handle_file":
                    report["orphan_avatars_would_delete"] += 1
                else:
                    report["dangling_meta_would_delete"] += 1
                tick.actions.append(
                    {**item, "action": "would_delete_avatar_file", "target": str(path)}
                )
                if len(report["items"]) < MAX_INITIATIVE_AUDIT_SAMPLES:
                    report["items"].append(dict(item))
                continue
            # Re-check immediately before unlink: the file may have been
            # swapped for a symlink after the inventory scan (wp-4y0.76
            # review). Never unlink through a link.
            try:
                if path.is_symlink():
                    report["skipped_symlinks"] += 1
                    tick.skipped.append(
                        {
                            "phase": "orphan_avatars",
                            "target": path.name,
                            "reason": "symlink_at_unlink",
                        }
                    )
                    continue
            except OSError as exc:
                report["errors"].append(
                    f"{path.name}: symlink_check_failed: {type(exc).__name__}: {exc}"
                )
                continue
            try:
                path.unlink()
            except OSError as exc:
                report["errors"].append(f"{path.name}: {type(exc).__name__}: {exc}")
                continue
            if kind == "stale_temp":
                report["stale_avatar_temps_deleted"] += 1
            elif kind == "orphan_handle_file":
                report["orphan_avatars_deleted"] += 1
            else:
                report["dangling_meta_deleted"] += 1
            tick.actions.append(
                {**item, "action": "delete_avatar_file", "target": str(path)}
            )
            if len(report["items"]) < MAX_INITIATIVE_AUDIT_SAMPLES:
                report["items"].append(dict(item))


# Module-level helpers used by the initiatives & worktrees phases (defined
# after the class so the class body stays readable; resolved at call time).

# Deterministic audit ordering for the orphan-avatar sweep (wp-4y0.76): temps
# first, then orphaned handle files, then dangling sidecars; ties by filename.
_AVATAR_CLEANUP_KIND_ORDER = {"stale_temp": 0, "orphan_handle_file": 1, "dangling_meta": 2}


def _is_avatar_tmp_name(name: str) -> bool:
    """True when *name* is an avatar-pipeline temp or crash-leftover file.

    The pipeline stages renders and sidecar writes through ``tempfile.mkstemp``
    (``.avatar-*.webp.tmp`` / ``.avatar-meta-*.json``), and other tools may
    leave ``*.tmp``, ``*.tmp.<n>`` or ``*.part`` beside them. A real avatar is
    ``<handle>.webp`` / ``<handle>.meta.json`` and a handle slug can never
    contain a dot, so these patterns cannot collide with a valid avatar file.
    """
    lowered = str(name or "").lower()
    if lowered.startswith(".avatar-"):
        return True
    if lowered.endswith(".tmp") or lowered.endswith(".part"):
        return True
    return ".tmp." in lowered


def _session_is_live_or_protected(sess: dict, safety) -> bool:
    """True when a session record is not archived AND is live or protected.

    Live/protected = any of its id forms is in the tick's active or protected
    thread sets, its status is in ``ACTIVE_THREAD_STATUSES``, or it has a
    pending approval. Archived sessions are never live.
    """
    if not isinstance(sess, dict) or bool(sess.get("archived")):
        return False
    forms = _session_id_forms(sess)
    if any(f in safety.active_thread_ids or f in safety.protected_thread_ids for f in forms):
        return True
    if str(sess.get("status") or "").strip().lower() in ACTIVE_THREAD_STATUSES:
        return True
    try:
        pending = int(sess.get("pending_approval_count") or 0)
    except (TypeError, ValueError):
        pending = 0
    if pending:
        return True
    return False


def _project_thread_attached_live(
    pid: str,
    thread_projects: dict[str, str],
    sessions: list[dict],
    safety,
) -> bool:
    """True when a live/protected session or thread is attached to ``pid``.

    Attached means the session carries ``project_id == pid``, or one of its id
    forms is mapped to ``pid`` in the index ``thread_projects`` map. Archived
    sessions never block.
    """
    pid_text = str(pid or "").strip()
    if not pid_text:
        return False
    for sess in sessions:
        if bool(sess.get("archived")):
            continue
        if str(sess.get("project_id") or "").strip() == pid_text:
            if _session_is_live_or_protected(sess, safety):
                return True
        forms = _session_id_forms(sess)
        if any(thread_projects.get(f) == pid_text for f in forms):
            if _session_is_live_or_protected(sess, safety):
                return True
    return False


def _project_lead_seat_live(rec: dict, sessions: list[dict]) -> bool:
    """True when the project's — or one of its Packs' — Lead seat matches a
    non-archived session record.

    Mirrors the seat keys ``_build_safety_context`` protects; the safety context
    protects every Lead Alpha seat unconditionally, so any non-archived session
    bound to the seat keeps the project alive (fail-safe). A lead id with no
    session record (a dead seat) does not block.
    """
    lead_tids: set[str] = set()

    def collect(item) -> None:
        if not isinstance(item, dict):
            return
        for key in ("lead_thread_id", "lead_id", "alpha_id", "lead_session_id"):
            val = item.get(key)
            if val and str(val).strip():
                lead_tids.add(str(val).strip())
                break

    collect(rec)
    packs = rec.get("packs")
    if isinstance(packs, list):
        for pack in packs:
            collect(pack)
    if not lead_tids:
        return False
    for sess in sessions:
        if bool(sess.get("archived")):
            continue
        if any(f in lead_tids for f in _session_id_forms(sess)):
            return True
    return False


def _normalize_beads_map(raw: Any) -> dict[str, dict[str, Any]] | None:
    """Normalize a list or dict of Bead records into ``{bead_id: record}``."""
    if isinstance(raw, list):
        out: dict[str, dict[str, Any]] = {}
        for rec in raw:
            if isinstance(rec, dict):
                bid = str(rec.get("id") or rec.get("bead_id") or "").strip()
                if bid:
                    out[bid] = rec
        return out
    if isinstance(raw, dict):
        out = {}
        for key, rec in raw.items():
            if isinstance(rec, dict):
                bid = str(rec.get("id") or rec.get("bead_id") or key or "").strip()
                if bid:
                    out[bid] = rec
        return out
    return None


def _bead_issue_type(bead: dict[str, Any]) -> str:
    return str(bead.get("issue_type") or bead.get("type") or "task").strip().lower() or "task"


def _bead_labels_lower(bead: dict[str, Any]) -> list[str]:
    raw = bead.get("labels")
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return []
    out: list[str] = []
    for item in raw:
        if isinstance(item, str):
            tok = item.strip().lower()
            if tok:
                out.append(tok)
    return out


def _is_initiative_bead(bead: dict[str, Any]) -> bool:
    """True when ``bead`` is an Initiative (``issue_type == 'epic'`` or ``initiative`` label)."""
    if _bead_issue_type(bead) == "epic":
        return True
    return "initiative" in _bead_labels_lower(bead)


def _extract_initiative_slug(bead: dict[str, Any]) -> str | None:
    for tok in _bead_labels_lower(bead):
        if tok.startswith("initiative:"):
            slug = tok[len("initiative:"):].strip()
            if slug:
                return slug
    return None


def _extract_bead_parent_id(bead: dict[str, Any], bid: str) -> str | None:
    """Best-effort parent/epic id from direct fields or ``parent-child`` dependencies."""
    for key in ("parent", "parent_id", "epic_id"):
        val = bead.get(key)
        if isinstance(val, str) and val.strip():
            cand = val.strip()
            if cand != bid:
                return cand
    deps = bead.get("dependencies")
    if isinstance(deps, list):
        for item in deps:
            if not isinstance(item, dict):
                continue
            kind = str(item.get("type") or item.get("dependency_type") or "").strip().lower()
            if kind != "parent-child":
                continue
            for dep_key in ("depends_on_id", "id", "target"):
                val = item.get(dep_key)
                if isinstance(val, str) and val.strip():
                    cand = val.strip()
                    if cand != bid:
                        return cand
    return None


def audit_project_initiatives(
    beads: dict[str, dict[str, Any]] | list[dict[str, Any]],
    *,
    project_id: str = "",
) -> dict[str, Any]:
    """Audit one project's Beads for orphaned non-epics and drifted Initiatives.

    Pure read-only helper: returns ``orphaned_beads`` and ``drifted_initiatives``
    in deterministic bead-id order.
    """
    by_id = _normalize_beads_map(beads) or {}
    sorted_ids = sorted(by_id.keys())

    initiative_ids: set[str] = set()
    epic_by_slug: dict[str, str] = {}
    for bid in sorted_ids:
        bead = by_id[bid]
        if _is_initiative_bead(bead):
            initiative_ids.add(bid)
            slug = _extract_initiative_slug(bead)
            if slug:
                epic_by_slug.setdefault(slug, bid)

    direct_parent: dict[str, str | None] = {}
    for bid in sorted_ids:
        bead = by_id[bid]
        parent = _extract_bead_parent_id(bead, bid)
        if parent is None and bid not in initiative_ids:
            slug = _extract_initiative_slug(bead)
            if slug and slug in epic_by_slug:
                parent = epic_by_slug[slug]
        direct_parent[bid] = parent

    def _nearest_initiative_ancestor(bid: str) -> str | None:
        cur = direct_parent.get(bid)
        visited: set[str] = {bid}
        depth = 0
        while cur and cur not in visited and depth < 8:
            if cur in initiative_ids:
                return cur
            visited.add(cur)
            cur = direct_parent.get(cur)
            depth += 1
        return None

    orphaned_beads: list[dict[str, Any]] = []
    children_by_epic: dict[str, list[tuple[str, dict[str, Any]]]] = {eid: [] for eid in initiative_ids}

    for bid in sorted_ids:
        bead = by_id[bid]
        status = str(bead.get("status") or "").strip().lower()
        is_init = bid in initiative_ids
        epic_anc = _nearest_initiative_ancestor(bid)
        if epic_anc is not None and epic_anc != bid and epic_anc in children_by_epic:
            children_by_epic[epic_anc].append((bid, bead))
        if not is_init and status in _ORPHAN_CHECK_STATUSES and not epic_anc:
            orphaned_beads.append({
                "project_id": project_id,
                "bead_id": bid,
                "title": str(bead.get("title") or "")[:160],
                "status": status,
                "issue_type": _bead_issue_type(bead),
                "priority": bead.get("priority"),
                "reason": "missing_parent_initiative",
            })

    drifted_initiatives: list[dict[str, Any]] = []
    for eid in sorted(initiative_ids):
        epic = by_id[eid]
        children = children_by_epic.get(eid) or []
        if not children:
            continue
        epic_status = str(epic.get("status") or "").strip().lower()
        children_total = len(children)
        children_closed = 0
        children_in_progress = 0
        children_blocked = 0
        children_open = 0
        for _cid, child in children:
            cst = str(child.get("status") or "").strip().lower()
            if cst == "closed":
                children_closed += 1
            elif cst == "in_progress":
                children_in_progress += 1
            elif cst == "blocked":
                children_blocked += 1
            elif cst == "open":
                children_open += 1
        children_non_closed = children_total - children_closed
        drift_reason: str | None = None
        expected_status: str | None = None
        if epic_status in ("open", "in_progress") and children_closed == children_total:
            drift_reason = "all_children_closed"
            expected_status = "closed"
        elif epic_status == "closed" and children_non_closed >= 1:
            drift_reason = "closed_with_open_children"
            expected_status = "in_progress" if children_in_progress > 0 else "open"
        elif epic_status == "open" and children_in_progress >= 1:
            drift_reason = "open_with_in_progress_children"
            expected_status = "in_progress"
        if drift_reason is not None:
            drifted_initiatives.append({
                "project_id": project_id,
                "bead_id": eid,
                "title": str(epic.get("title") or "")[:160],
                "current_status": epic_status,
                "expected_status": expected_status,
                "drift_reason": drift_reason,
                "children_total": children_total,
                "children_closed": children_closed,
                "children_in_progress": children_in_progress,
                "children_open": children_open,
                "children_blocked": children_blocked,
            })

    return {
        "orphaned_beads": orphaned_beads,
        "drifted_initiatives": drifted_initiatives,
    }


_MAIN_REFS = ("main", "master", "origin/main", "origin/master")


def _parse_worktree_porcelain(output: str) -> list[dict[str, Any]]:
    """Parse ``git worktree list --porcelain`` into entry dicts."""
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in (output or "").splitlines():
        line = line.rstrip()
        if not line.strip():
            if current is not None:
                entries.append(current)
                current = None
            continue
        if line.startswith("worktree "):
            if current is not None:
                entries.append(current)
            current = {
                "path": line[len("worktree "):].strip(),
                "head": None,
                "branch": None,
                "detached": False,
                "bare": False,
                "prunable": False,
                "locked": False,
            }
        elif current is None:
            continue
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            current["branch"] = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        elif line.startswith("detached"):
            current["detached"] = True
        elif line.startswith("bare"):
            current["bare"] = True
        elif line == "prunable" or line.startswith("prunable "):
            current["prunable"] = True
        elif line == "locked" or line.startswith("locked "):
            current["locked"] = True
    if current is not None:
        entries.append(current)
    return entries
