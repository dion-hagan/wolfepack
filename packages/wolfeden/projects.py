"""WolfeDen Projects store (v3): group threads into projects and Packs, compute live spend & status.

Canonical per-project state lives in ``~/.wolfepack/projects/<project-id>/project.json``;
``~/.claude/wolfeden-projects.json`` stays the lightweight index plus the
``thread_projects`` mapping. Legacy v1/v2 records migrate lazily on first load:
every project gains a ``packs`` list (v3) whose primary Pack mirrors the
top-level seat and model-stack fields.

An optional, strictly limited in-repo override (``<root_cwd>/.wolfepack/project.json``
or ``project.yaml``) may supply team-shareable fields only; it can never widen the
filesystem fence, change the model stack, or move the project root.
"""

import copy
import datetime
import json
import os
import pathlib
import re
import shutil
import tempfile
import threading
import uuid

PROJECTS_PATH = pathlib.Path.home() / ".claude" / "wolfeden-projects.json"
PROJECTS_DIR = pathlib.Path.home() / ".wolfepack" / "projects"
DEN_LEAD_PATH = pathlib.Path.home() / ".wolfepack" / "den-lead.json"

_DEFAULT_PROJECTS_PATH = PROJECTS_PATH
_DEFAULT_PROJECTS_DIR = PROJECTS_DIR
_DEFAULT_DEN_LEAD_PATH = DEN_LEAD_PATH

PROJECT_SCHEMA_VERSION = 3
DEN_LEAD_SCHEMA_VERSION = 1
VALID_DIRECT_WAKE_POLICIES = ("only_when_no_live_lead", "never")
RESERVED_PROJECT_SLUGS = frozenset({"den"})
VALID_PROJECT_STATUSES = ("active", "paused", "completed", "archived")
#: Provenance of a project record (wp-4y0.31): who or what created it. Projects
#: with ``origin == "user"`` (human/UI creates) are never pruned by the janitor's
#: leaked-project sweeper; ``test`` / ``api`` / ``system`` records with temp or
#: missing cwds are prune candidates once the janitor's guardrails pass.
VALID_PROJECT_ORIGINS = ("user", "api", "test", "system")
VALID_ISOLATION_MODES = ("write_fenced", "strict", "advisory")
VALID_EXTRA_DIR_MODES = ("ro", "rw")
VALID_PACK_STATES = ("active", "standby", "draining", "paused", "quota_exhausted")
VALID_PACK_MODES = ("single", "failover", "simultaneous")
VALID_PACK_ROUTING = ("priority_or_label", "priority", "label", "round_robin")
#: Roles a registered domain-Alpha seat may declare (wp-bl9.3). Purely
#: registration metadata: a role never grants authority — the existing
#: Tier-3 / model-stack authorization stays the single source of truth, and
#: no helper in this module derives privilege from seat fields or profiles.
VALID_DOMAIN_ALPHA_ROLES = ("alpha", "beta", "pup", "reviewer", "lead")
#: Durable stack-cutover states a registered seat carries (wp-bl9.3 M2).
#: ``pending``/``failed`` are retry markers the approved-cutover executor and
#: the Pulse resume path read; ``handed_off`` means the seat completed.
#: System-managed state — a client payload never sets it and it is inert
#: registration metadata (like ``role``) that never grants authority.
SEAT_CUTOVER_STATES = ("pending", "handed_off", "failed")
#: Upper bound on registered seats per Pack (schema guard against unbounded arrays).
MAX_DOMAIN_ALPHAS_PER_PACK = 16
VALID_PERMISSION_DELEGATION_MODES = ("beta_delegated", "alpha_auto", "human_only")
VALID_PERMISSION_PRESETS = (
    "git-local",
    "python-dev",
    "web-deno-node",
    "go-dev",
    "shell-inspect",
    # Opt-in only: never auto-detected (see ``_PRESET_MARKERS``).
    "app-ops",
)
# wp-h9q.7: Gate 0 execution modes (mirrors permissions.VALID_GATE0_MODES).
# ``autonomous_in_fence`` is the default; ``strict_allowlist`` opts a project into
# the legacy preset/allow-list gating. Both modes evaluate the hard Tier-3 red
# lines and the strict project/worktree path fence first.
VALID_GATE0_MODES = ("autonomous_in_fence", "strict_allowlist")
DEFAULT_GATE0_MODE = "autonomous_in_fence"
DEFAULT_PERMISSION_DELEGATION = {
    "mode": "beta_delegated",
    "presets": ["shell-inspect"],
    "delegated_betas": "all_project_betas",
    "scope_cap": "project_safe",
    "gate0_mode": DEFAULT_GATE0_MODE,
}
# Neutral default model-stack id (wp-4y0.70): never a blind "claude". Use
# get_default_model_stack_id() to resolve the environment-aware default
# (config -> profiles -> Den Lead -> env -> detection) for new records.
DEFAULT_MODEL_STACK_ID = "auto"
DEFAULT_BRIDGE_POLICY = {
    "allow_incoming_inbox": True,
    "allow_incoming_dispatch": True,
    "max_dispatch_hops": 2,
    "dispatch_cooldown_sec": 30,
    "allow_beta_council_consults": False,
}
DEFAULT_PACK_POLICY = {
    "mode": "single",
    "auto_failover": False,
    "failover_quota_pct": 90,
    "routing": "priority_or_label",
}
#: Per-project Ready-Queue Auto-Wake (wp-bl9.1): opt-in background watcher that
#: nudges an idle Lead Alpha when its project's ``bd ready`` queue changes.
DEFAULT_AUTO_DRAIN_READY = False
DEFAULT_AUTO_DRAIN_MIN_PRIORITY = "all"
ALLOWED_AUTO_DRAIN_MIN_PRIORITIES = ("all", "p0_p1")
DEFAULT_AUTO_DRAIN_COOLDOWN_SEC = 120
MIN_AUTO_DRAIN_COOLDOWN_SEC = 30
MAX_AUTO_DRAIN_COOLDOWN_SEC = 3600
DEFAULT_PROJECT_COLORS = (
    "#e89c52",
    "#5bc0eb",
    "#6bc48c",
    "#b494ef",
    "#e87a90",
    "#64bdd6",
)

#: Fields an in-repo ``.wolfepack/project.{json,yaml}`` may override (never anything else).
SAFE_IN_REPO_OVERRIDE_FIELDS = ("description", "repo_slug", "check_cmd")

#: Fields that always stay authoritative in the user-home manifest.
PROTECTED_PROJECT_FIELDS = (
    "root_cwd",
    "cwd",
    "extra_dirs",
    "isolation_mode",
    "model_stack_id",
    "lead_alpha_handle",
    "lead_thread_id",
    "bridge_policy",
    "pending_stack_proposal",
    "permission_delegation",
    "auto_drain_ready",
    "auto_drain_min_priority",
    "auto_drain_cooldown_sec",
    "id",
    "version",
    "slug",
    "origin",
)

_OVERRIDE_LIMITS = {"description": 500, "repo_slug": 160, "check_cmd": 300}

_SAFE_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_HANDLE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
_STACK_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_PACK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

_UNSET = object()

_PROJECTS_LOCK = threading.RLock()


class PackDeleteBlockedError(ValueError):
    """Raised when a pack cannot be deleted (last pack or has running threads)."""

    def __init__(self, message: str, *, code: str = "pack_delete_blocked", running_thread_ids=None):
        super().__init__(message)
        self.code = code
        self.running_thread_ids = list(running_thread_ids or [])


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _resolve_path(path) -> pathlib.Path:
    if path is None:
        return pathlib.Path(PROJECTS_PATH)
    return pathlib.Path(path)


def _resolve_projects_dir(projects_dir=None, index_path=None) -> pathlib.Path:
    """Resolve the per-project manifest directory (explicit arg > patched global > env > index sibling)."""
    if projects_dir is not None:
        return pathlib.Path(projects_dir)
    if pathlib.Path(PROJECTS_DIR) != pathlib.Path(_DEFAULT_PROJECTS_DIR):
        return pathlib.Path(PROJECTS_DIR)
    override = os.environ.get("WOLFEPACK_PROJECTS_DIR", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    if index_path is not None:
        try:
            resolved_idx = pathlib.Path(index_path).resolve()
            if resolved_idx != pathlib.Path(_DEFAULT_PROJECTS_PATH).resolve():
                return pathlib.Path(index_path).parent / "projects"
        except (OSError, RuntimeError, ValueError):
            pass
    # Hermetic-test guard: a caller that only patched ``PROJECTS_PATH`` must not touch real home storage.
    try:
        if pathlib.Path(PROJECTS_PATH).resolve() != pathlib.Path(_DEFAULT_PROJECTS_PATH).resolve():
            return pathlib.Path(PROJECTS_PATH).parent / "projects"
    except (OSError, RuntimeError, ValueError):
        pass
    return pathlib.Path(PROJECTS_DIR)


def _resolve_den_lead_path(den_lead_path=None, projects_dir=None, index_path=None) -> pathlib.Path:
    """Resolve the Den Lead config path (explicit arg > patched global > env > projects_dir sibling)."""
    if den_lead_path is not None:
        return pathlib.Path(den_lead_path)
    if pathlib.Path(DEN_LEAD_PATH) != pathlib.Path(_DEFAULT_DEN_LEAD_PATH):
        return pathlib.Path(DEN_LEAD_PATH)
    override = os.environ.get("WOLFEPACK_DEN_LEAD_PATH", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    # Hermetic-test guard: when projects storage is patched to a temp dir, keep den-lead.json beside it.
    try:
        resolved_pdir = _resolve_projects_dir(projects_dir, index_path)
        if resolved_pdir.resolve() != pathlib.Path(_DEFAULT_PROJECTS_DIR).resolve():
            return resolved_pdir.parent / "den-lead.json"
    except (OSError, RuntimeError, ValueError):
        pass
    return pathlib.Path(DEN_LEAD_PATH)


def default_den_lead() -> dict:
    """Return a clean default Den Lead config record."""
    return {
        "version": DEN_LEAD_SCHEMA_VERSION,
        "alpha_handle": None,
        "thread_id": None,
        "model_stack_id": DEFAULT_MODEL_STACK_ID,
        "scope": "den",
        "direct_wake_policy": "only_when_no_live_lead",
        "can_solve_alpha_permissions": True,
        "updated_at": "",
    }


def _normalize_direct_wake_policy(val, *, strict=False) -> str:
    text = str(val or "only_when_no_live_lead").strip().lower()
    if text in VALID_DIRECT_WAKE_POLICIES:
        return text
    if strict:
        raise ValueError(
            f"Invalid direct_wake_policy '{val}'; expected one of {VALID_DIRECT_WAKE_POLICIES}"
        )
    return "only_when_no_live_lead"


def _normalize_den_lead_record(raw, *, strict=False) -> dict:
    data = raw if isinstance(raw, dict) else {}
    alpha_handle = _normalize_handle(data.get("alpha_handle"), strict=strict)
    raw_tid = data.get("thread_id")
    if raw_tid is None:
        thread_id = None
    else:
        if strict and not isinstance(raw_tid, str):
            raise ValueError("thread_id must be a string or null")
        thread_id = _clean_str(raw_tid, 240) or None
    model_stack_id = _normalize_model_stack_id(data.get("model_stack_id"), strict=strict)
    policy = _normalize_direct_wake_policy(data.get("direct_wake_policy"), strict=strict)
    raw_solve = data.get("can_solve_alpha_permissions", True)
    if strict and not isinstance(raw_solve, bool):
        raise ValueError("can_solve_alpha_permissions must be a boolean")
    can_solve = _coerce_bool(raw_solve, True)
    updated_at = _clean_str(data.get("updated_at") or "", 48)
    return {
        "version": DEN_LEAD_SCHEMA_VERSION,
        "alpha_handle": alpha_handle,
        "thread_id": thread_id,
        "model_stack_id": model_stack_id,
        "scope": "den",
        "direct_wake_policy": policy,
        "can_solve_alpha_permissions": can_solve,
        "updated_at": updated_at,
    }


def load_den_lead(*, path=None, projects_dir=None, den_lead_path=None) -> dict:
    """Load and normalize the singleton Den Lead config from ``den-lead.json``."""
    dl_path = _resolve_den_lead_path(den_lead_path=den_lead_path, projects_dir=projects_dir, index_path=path)
    with _PROJECTS_LOCK:
        raw = _read_json_file(dl_path) if dl_path.is_file() else {}
        return copy.deepcopy(_normalize_den_lead_record(raw, strict=False))


def update_den_lead(payload, *, path=None, projects_dir=None, den_lead_path=None) -> dict:
    """Atomically update ``den-lead.json`` and clear any legacy single-project thread binding."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    dl_path = _resolve_den_lead_path(den_lead_path=den_lead_path, projects_dir=pdir, index_path=target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        current_raw = _read_json_file(dl_path) if dl_path.is_file() else {}
        merged = _normalize_den_lead_record(current_raw, strict=False)
        for key in (
            "alpha_handle",
            "thread_id",
            "model_stack_id",
            "direct_wake_policy",
            "can_solve_alpha_permissions",
        ):
            if key in payload:
                merged[key] = payload[key]
        merged["updated_at"] = now
        updated = _normalize_den_lead_record(merged, strict=True)
        updated["updated_at"] = now

        # Promoting a thread to Den Lead clears any legacy single-project assignment
        # (both thread_projects and any project's lead_thread_id pointing at it).
        new_tid = updated.get("thread_id")
        if new_tid:
            state = _load_unlocked(target, pdir)
            changed_projects = []
            state_dirty = False
            if new_tid in state["thread_projects"]:
                state["thread_projects"].pop(new_tid, None)
                state_dirty = True
            for proj in state["projects"]:
                proj_changed = False
                if str(proj.get("lead_thread_id") or "").strip() == new_tid:
                    proj["lead_thread_id"] = None
                    proj_changed = True
                for pack in proj.get("packs") or []:
                    if not isinstance(pack, dict):
                        continue
                    # wp-bl9.3: unbind any registered seat whose thread was
                    # promoted to Den Lead so no seat keeps a stale binding.
                    for seat in _pack_seats(pack):
                        if str(seat.get("thread_id") or "").strip() == new_tid:
                            seat["thread_id"] = None
                            proj_changed = True
                    if str(pack.get("lead_thread_id") or "").strip() == new_tid:
                        pack["lead_thread_id"] = None
                        proj_changed = True
                tp_packs = proj.get("thread_packs")
                if isinstance(tp_packs, dict) and new_tid in tp_packs:
                    tp_packs.pop(new_tid, None)
                    proj_changed = True
                if proj_changed:
                    _sync_project_pack_mirrors(proj)
                    proj["updated_at"] = now
                    changed_projects.append(proj)
                    state_dirty = True
            if state_dirty:
                for proj in changed_projects:
                    _atomic_write_json(pathlib.Path(pdir) / proj["id"] / "project.json", proj)
                _atomic_write_json(target, state)

        _atomic_write_json(dl_path, updated)
        return copy.deepcopy(updated)


def _atomic_write_json(target: pathlib.Path, data: dict) -> None:
    target = pathlib.Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(data, indent=2) + "\n")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _clean_str(val, limit=120) -> str:
    text = str(val or "").strip()
    return text[:limit]


def _clean_project_id(val) -> str:
    text = str(val or "").strip()
    if not text or not _SAFE_PROJECT_ID_RE.match(text):
        return ""
    return text


def _coerce_bool(val, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    text = str(val or "").strip().lower()
    if text in ("true", "1", "yes", "on"):
        return True
    if text in ("false", "0", "no", "off"):
        return False
    return default


def _coerce_int(val, default: int, low: int, high: int) -> int:
    try:
        num = int(val)
    except (TypeError, ValueError):
        return default
    if num < low:
        return low
    if num > high:
        return high
    return num


def _normalize_status(val, default="active") -> str:
    st = str(val or default).strip().lower()
    if st in VALID_PROJECT_STATUSES:
        return st
    raise ValueError(f"Invalid project status '{val}'; expected one of {VALID_PROJECT_STATUSES}")


def _coerce_status(val, default="active") -> str:
    st = str(val or default).strip().lower()
    return st if st in VALID_PROJECT_STATUSES else default


def _normalize_color(val, fallback="#e89c52") -> str:
    raw = str(val or fallback).strip()
    if raw.startswith("#") and len(raw) in (4, 7):
        return raw
    return fallback


def _normalize_auto_drain_ready(val, *, strict=False) -> bool:
    """Coerce the per-project Ready-Queue Auto-Wake opt-in flag (default off)."""
    if val is None:
        return DEFAULT_AUTO_DRAIN_READY
    if strict and not isinstance(val, bool):
        raise ValueError("auto_drain_ready must be a boolean")
    return _coerce_bool(val, DEFAULT_AUTO_DRAIN_READY)


def _normalize_auto_drain_min_priority(val, *, strict=False) -> str:
    """Coerce the Ready-Queue Auto-Wake priority floor to a known token."""
    if val is None or str(val).strip() == "":
        return DEFAULT_AUTO_DRAIN_MIN_PRIORITY
    token = str(val).strip().lower()
    if token in ALLOWED_AUTO_DRAIN_MIN_PRIORITIES:
        return token
    if strict:
        raise ValueError(
            f"Invalid auto_drain_min_priority '{val}'; expected one of {ALLOWED_AUTO_DRAIN_MIN_PRIORITIES}"
        )
    return DEFAULT_AUTO_DRAIN_MIN_PRIORITY


def _normalize_auto_drain_cooldown_sec(val, *, strict=False) -> int:
    """Coerce the Ready-Queue Auto-Wake cooldown, clamped to ``30..3600`` seconds.

    Out-of-range integers clamp rather than raise (even under ``strict``) so
    ``PATCH /api/projects/<id>`` persists a usable value instead of a 400.
    """
    if val is None or val == "":
        return DEFAULT_AUTO_DRAIN_COOLDOWN_SEC
    if strict and (isinstance(val, bool) or isinstance(val, float)):
        raise ValueError("auto_drain_cooldown_sec must be an integer")
    try:
        num = int(val)
    except (TypeError, ValueError):
        if strict:
            raise ValueError("auto_drain_cooldown_sec must be an integer") from None
        return DEFAULT_AUTO_DRAIN_COOLDOWN_SEC
    if num < MIN_AUTO_DRAIN_COOLDOWN_SEC:
        return MIN_AUTO_DRAIN_COOLDOWN_SEC
    if num > MAX_AUTO_DRAIN_COOLDOWN_SEC:
        return MAX_AUTO_DRAIN_COOLDOWN_SEC
    return num


def _normalize_isolation_mode(val, *, strict=False) -> str:
    text = str(val or "write_fenced").strip().lower()
    if text in VALID_ISOLATION_MODES:
        return text
    if strict:
        raise ValueError(f"Invalid isolation_mode '{val}'; expected one of {VALID_ISOLATION_MODES}")
    return "write_fenced"


def _normalize_handle(val, *, strict=False):
    if val is None:
        return None
    text = str(val).strip()
    if text.startswith("@"):
        text = text[1:].strip()
    text = text.lower()
    if not text:
        return None
    if _HANDLE_RE.match(text):
        return text
    if strict:
        raise ValueError(
            f"Invalid lead_alpha_handle '{val}'; expected lowercase a-z, 0-9, '-' or '_' (max 24 chars)"
        )
    coerced = re.sub(r"[^a-z0-9_-]+", "-", text)[:24].strip("-_")
    if coerced and _HANDLE_RE.match(coerced):
        return coerced
    return None


def get_default_model_stack_id() -> str:
    """Resolve the default model-stack id for new/unnamed records (wp-4y0.70).

    Provider-agnostic: the sibling resolver walks explicit config, active
    profiles, Den Lead, ``WOLFEPACK_DEFAULT_PROVIDER`` and detected provider
    CLIs; a machine with no evidence at all gets the neutral ``"auto"`` —
    never a blind ``"claude"``. Claude stays fully supported: whenever it is
    configured or is the only detected CLI this still resolves to ``"claude"``.
    Falls back to :data:`DEFAULT_MODEL_STACK_ID` if the sibling module cannot
    be imported (isolation tests).
    """
    try:
        import provider_defaults as _provider_defaults  # local import: sibling module, optional in isolation
        return _provider_defaults.resolve_default_model_stack_id() or DEFAULT_MODEL_STACK_ID
    except Exception:
        return DEFAULT_MODEL_STACK_ID


def _normalize_model_stack_id(val, *, strict=False) -> str:
    text = str(val or "").strip()
    if not text:
        return get_default_model_stack_id()
    if _STACK_ID_RE.match(text):
        return text
    if strict:
        raise ValueError(
            f"Invalid model_stack_id '{val}'; expected letters, digits, '-' or '_' (max 64 chars)"
        )
    return get_default_model_stack_id()


def _normalize_bridge_policy(val, *, strict=False) -> dict:
    if val is None:
        return dict(DEFAULT_BRIDGE_POLICY)
    if not isinstance(val, dict):
        if strict:
            raise ValueError("bridge_policy must be a JSON object")
        return dict(DEFAULT_BRIDGE_POLICY)
    out = {}
    for key, default in DEFAULT_BRIDGE_POLICY.items():
        raw = val.get(key, default)
        if isinstance(default, bool):
            out[key] = _coerce_bool(raw, default)
        elif key == "max_dispatch_hops":
            out[key] = _coerce_int(raw, default, 1, 10)
        else:  # dispatch_cooldown_sec
            out[key] = _coerce_int(raw, default, 0, 3600)
    return out


#: Canonical ordering for detected permission presets.
_PRESET_ORDER = {name: i for i, name in enumerate(VALID_PERMISSION_PRESETS)}

#: Top-level repo markers that map to a permission preset.
_PRESET_MARKERS = {
    "git-local": (".git",),  # a directory (normal checkout) or a file (git worktree)
    "python-dev": ("requirements.txt", "pyproject.toml", "setup.py"),
    "web-deno-node": ("deno.json", "deno.jsonc", "package.json"),
    "go-dev": ("go.mod",),
}


def detect_project_presets(root_cwd) -> list:
    """Detect safe permission presets from a project root's top-level entries.

    ``git-local`` matches ``.git`` whether it is a directory (normal checkout) or a
    file (git worktree). ``shell-inspect`` is always included, last.
    """
    matched = set()
    try:
        root = pathlib.Path(str(root_cwd or "")).expanduser()
        if root.is_dir():
            try:
                entries = {entry.name for entry in root.iterdir()}
            except OSError:
                entries = set()
            for preset, markers in _PRESET_MARKERS.items():
                if any(marker in entries for marker in markers):
                    matched.add(preset)
    except (OSError, RuntimeError, ValueError):
        pass
    matched.add("shell-inspect")
    return sorted(matched, key=_PRESET_ORDER.get)


def _normalize_permission_delegation(val, *, root_cwd="", auto_detect=False, strict=False) -> dict:
    """Coerce ``permission_delegation`` into its canonical shape.

    ``strict=True`` raises ``ValueError`` on invalid user input (create/update);
    ``strict=False`` coerces whatever is on disk into a usable default.
    """
    default = dict(DEFAULT_PERMISSION_DELEGATION)
    if val is None:
        if auto_detect:
            default["presets"] = detect_project_presets(root_cwd)
        return default
    if not isinstance(val, dict):
        if strict:
            raise ValueError("permission_delegation must be a JSON object")
        return default

    raw_mode = val.get("mode")
    if raw_mode is None or not str(raw_mode).strip():
        mode = "beta_delegated"
    else:
        mode = str(raw_mode).strip().lower()
        if mode not in VALID_PERMISSION_DELEGATION_MODES:
            if strict:
                raise ValueError(
                    f"Invalid permission_delegation mode '{raw_mode}'; "
                    f"expected one of {VALID_PERMISSION_DELEGATION_MODES}"
                )
            mode = "beta_delegated"

    raw_presets = val.get("presets")
    if raw_presets is None:
        presets = detect_project_presets(root_cwd) if auto_detect else ["shell-inspect"]
    elif isinstance(raw_presets, (list, tuple)):
        presets = []
        seen_presets = set()
        for entry in raw_presets:
            name = str(entry or "").strip()
            if not name:
                if strict:
                    raise ValueError("permission_delegation presets must be non-empty strings")
                continue
            if name not in VALID_PERMISSION_PRESETS:
                if strict:
                    raise ValueError(
                        f"Unknown permission preset '{name}'; expected one of {VALID_PERMISSION_PRESETS}"
                    )
                continue
            dedupe_key = name.lower() if os.name == "nt" else name
            if dedupe_key in seen_presets:
                continue
            seen_presets.add(dedupe_key)
            presets.append(name)
        if not presets:
            presets = ["shell-inspect"]
    else:
        if strict:
            raise ValueError("permission_delegation presets must be a list")
        presets = ["shell-inspect"]

    raw_betas = val.get("delegated_betas")
    if raw_betas is None or str(raw_betas).strip() in ("", "all_project_betas"):
        delegated_betas = "all_project_betas"
    elif isinstance(raw_betas, (list, tuple)):
        delegated_betas = []
        seen_betas = set()
        for entry in raw_betas:
            tid = str(entry or "").strip()[:240]
            if not tid:
                if strict:
                    raise ValueError("delegated_betas entries must be non-empty thread ids")
                continue
            if tid in seen_betas:
                continue
            seen_betas.add(tid)
            delegated_betas.append(tid)
    else:
        if strict:
            raise ValueError("delegated_betas must be 'all_project_betas' or a list of thread ids")
        delegated_betas = "all_project_betas"

    raw_cap = val.get("scope_cap")
    if raw_cap is None or not str(raw_cap).strip():
        scope_cap = "project_safe"
    else:
        scope_cap = str(raw_cap).strip()
        if scope_cap != "project_safe":
            if strict:
                raise ValueError("permission_delegation scope_cap must be 'project_safe'")
            scope_cap = "project_safe"

    # wp-h9q.7: Gate 0 execution mode. Missing / None / empty falls back to the
    # default; an invalid value fails closed to strict_allowlist (never open), or
    # raises strictly on user input. ``mode`` above is untouched.
    raw_gate0 = val.get("gate0_mode")
    if raw_gate0 is None or not str(raw_gate0).strip():
        gate0_mode = DEFAULT_GATE0_MODE
    else:
        gate0_mode = str(raw_gate0).strip().lower()
        if gate0_mode not in VALID_GATE0_MODES:
            if strict:
                raise ValueError(
                    f"Invalid permission_delegation gate0_mode '{raw_gate0}'; "
                    f"expected one of {VALID_GATE0_MODES}"
                )
            gate0_mode = "strict_allowlist"

    return {
        "mode": mode,
        "presets": presets,
        "delegated_betas": delegated_betas,
        "scope_cap": scope_cap,
        "gate0_mode": gate0_mode,
    }


def _is_sensitive_extra_dir(path_obj: pathlib.Path) -> bool:
    """Ask the permissions module (safely) whether a directory is root/home/credentials."""
    try:
        import permissions as _permissions  # local import: sibling module, optional in isolation
    except Exception:
        _permissions = None
    if _permissions is not None:
        checker = getattr(_permissions, "_is_sensitive_directory", None)
        if callable(checker):
            try:
                return bool(checker(path_obj))
            except Exception:
                return True
    # Fail-closed fallback when permissions.py cannot be imported.
    try:
        resolved = path_obj.resolve()
        if resolved == resolved.parent:
            return True
        if resolved == pathlib.Path.home().resolve():
            return True
    except (OSError, RuntimeError, ValueError):
        return True
    return False


def _normalize_extra_dirs(val, *, strict=False) -> list:
    if val is None:
        return []
    if not isinstance(val, (list, tuple)):
        if strict:
            raise ValueError("extra_dirs must be a list")
        return []
    out = []
    seen = set()
    for entry in val:
        if isinstance(entry, str):
            raw_path, raw_mode = entry, "ro"
        elif isinstance(entry, dict):
            raw_path = entry.get("path") or entry.get("dir") or ""
            raw_mode = entry.get("mode") or "ro"
        else:
            if strict:
                raise ValueError("Each extra_dirs entry must be a path string or an object")
            continue
        clean_path = str(raw_path or "").strip()
        if not clean_path:
            if strict:
                raise ValueError("extra_dirs path is required")
            continue
        mode = str(raw_mode or "ro").strip().lower()
        if mode not in VALID_EXTRA_DIR_MODES:
            if strict:
                raise ValueError(
                    f"Invalid extra_dirs mode '{raw_mode}'; expected one of {VALID_EXTRA_DIR_MODES}"
                )
            mode = "ro"
        try:
            resolved = pathlib.Path(clean_path).expanduser().resolve(strict=False)
        except (OSError, RuntimeError, ValueError) as exc:
            if strict:
                raise ValueError(f"invalid extra_dirs path: {exc}") from exc
            continue
        if _is_sensitive_extra_dir(resolved):
            if strict:
                raise ValueError(
                    "extra_dirs path cannot be a filesystem root, home directory, or sensitive credential directory"
                )
            continue
        norm = str(resolved).replace("\\", "/").rstrip("/") or str(resolved).replace("\\", "/")
        dedupe_key = norm.lower() if os.name == "nt" else norm
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        out.append({"path": norm, "mode": mode})
    return out


def _slugify(text, fallback="project") -> str:
    raw = str(text or "").strip().lower()
    raw = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")[:64].strip("-")
    if raw:
        return raw
    fallback_slug = re.sub(r"[^a-z0-9]+", "-", str(fallback or "").strip().lower()).strip("-")[:64].strip("-")
    return fallback_slug or "project"


def _unique_slug(base: str, used_slugs) -> str:
    existing = {str(s or "").strip().lower() for s in (used_slugs or []) if str(s or "").strip()}
    existing.update(RESERVED_PROJECT_SLUGS)
    base = str(base or "")[:64].rstrip("-_") or "project"
    if base not in existing:
        return base
    n = 2
    while True:
        suffix = f"-{n}"
        stem = base[: max(1, 64 - len(suffix))].rstrip("-_") or "p"
        cand = f"{stem}{suffix}"
        if cand not in existing:
            return cand
        n += 1


def _normalize_explicit_slug(raw) -> str:
    """Normalize a user-supplied slug string, tolerating a leading ``#``.

    Returns ``""`` when the value is blank or contains no alphanumeric
    characters (so the caller falls back to regenerating from the project name).
    Values that already match ``_SLUG_RE`` pass through unchanged (preserving
    underscores); anything else is slugified without a fallback id.
    """
    stripped = str(raw or "").strip().lstrip("#").strip().lower()
    if not stripped:
        return ""
    if _SLUG_RE.match(stripped):
        return stripped
    return re.sub(r"[^a-z0-9]+", "-", stripped).strip("-")[:64].strip("-")


def _normalize_pending_proposal(val):
    if not isinstance(val, dict):
        return None
    return copy.deepcopy(val)


def _clean_pack_id(val) -> str:
    text = str(val or "").strip()
    if not text or not _PACK_ID_RE.match(text):
        return ""
    return text


def _normalize_pack_state(val, *, strict=False) -> str:
    text = str(val or "active").strip().lower()
    if text in VALID_PACK_STATES:
        return text
    if strict:
        raise ValueError(f"Invalid pack state '{val}'; expected one of {VALID_PACK_STATES}")
    return "active"


def _normalize_pack_policy(val, *, strict=False, pack_count=1) -> dict:
    """Coerce a pack routing policy; a single-pack project always runs ``single``."""
    if val is None:
        val = {}
    if not isinstance(val, dict):
        if strict:
            raise ValueError("pack_policy must be a JSON object")
        val = {}
    mode = str(val.get("mode") or DEFAULT_PACK_POLICY["mode"]).strip().lower()
    if mode not in VALID_PACK_MODES:
        if strict:
            raise ValueError(f"Invalid pack_policy mode '{mode}'; expected one of {VALID_PACK_MODES}")
        mode = DEFAULT_PACK_POLICY["mode"]
    if pack_count <= 1:
        # Failover/simultaneous routing is meaningless with a single Pack.
        mode = "single"
    routing = str(val.get("routing") or DEFAULT_PACK_POLICY["routing"]).strip().lower()
    if routing not in VALID_PACK_ROUTING:
        if strict:
            raise ValueError(f"Invalid pack_policy routing '{routing}'; expected one of {VALID_PACK_ROUTING}")
        routing = DEFAULT_PACK_POLICY["routing"]
    normalized = {
        "mode": mode,
        "auto_failover": _coerce_bool(
            val.get("auto_failover", DEFAULT_PACK_POLICY["auto_failover"]),
            DEFAULT_PACK_POLICY["auto_failover"],
        ),
        "failover_quota_pct": _coerce_int(
            val.get("failover_quota_pct", DEFAULT_PACK_POLICY["failover_quota_pct"]),
            DEFAULT_PACK_POLICY["failover_quota_pct"],
            50,
            100,
        ),
        "routing": routing,
    }
    # wp-bl9.4: preserve the optional ping-pong cooldown (0..86400s). Omitted
    # when absent or equal to the engine default (300s) so previously
    # normalized dicts keep their exact shape for existing tests/consumers.
    if "failover_cooldown_seconds" in val:
        cooldown = _coerce_int(val.get("failover_cooldown_seconds"), 300, 0, 86400)
        if cooldown != 300:
            normalized["failover_cooldown_seconds"] = cooldown
    return normalized


def _normalize_label_affinity(val, *, strict=False) -> list:
    """Coerce label-affinity input (list/tuple/comma string) to unique lowercase tokens (max 32)."""
    if val is None:
        items = []
    elif isinstance(val, str):
        items = val.split(",")
    elif isinstance(val, (list, tuple, set, frozenset)):
        items = list(val)
    else:
        if strict:
            raise ValueError("label_affinity must be a list of strings or a comma-separated string")
        items = []
    tokens: list = []
    for item in items:
        token = str(item or "").strip().lower()
        if not token or token in tokens:
            continue
        tokens.append(token[:64])
        if len(tokens) >= 32:
            break
    return tokens


def _normalize_domain(val, *, strict=False) -> str:
    """Normalize a registered domain-Alpha ``domain`` token (wp-bl9.3).

    Lowercase ``[a-z0-9_-]`` up to 64 chars (slug-like). Blank or unusable
    values coerce to ``""`` (the legacy-derived seat carries no domain);
    ``strict=True`` raises on a non-string or an unparseable token.
    """
    if val is None:
        return ""
    if not isinstance(val, str):
        if strict:
            raise ValueError("domain must be a string")
        return ""
    text = re.sub(r"[^a-z0-9]+", "-", val.strip().lower())
    text = re.sub(r"-{2,}", "-", text).strip("-")[:64].strip("-")
    if not text and val.strip():
        if strict:
            raise ValueError(f"Invalid domain '{val}'")
        return ""
    return text


def _normalize_domain_alpha_role(val, *, strict=False) -> str:
    """Normalize a seat ``role`` token against :data:`VALID_DOMAIN_ALPHA_ROLES`.

    Registration metadata only — the role never grants authority. Unknown
    tokens coerce to ``"alpha"`` on permissive reads and raise under
    ``strict=True``.
    """
    token = str(val or "").strip().lower()
    if not token:
        return "alpha"
    if token in VALID_DOMAIN_ALPHA_ROLES:
        return token
    if strict:
        raise ValueError(
            f"Invalid domain alpha role '{val}'; expected one of {VALID_DOMAIN_ALPHA_ROLES}"
        )
    return "alpha"


def _normalize_domain_alpha_seat(raw, *, strict=False, fallback_stack_id="", seen_handles=None, seen_thread_ids=None):
    """Coerce one raw ``domain_alphas`` entry into the canonical seat shape (wp-bl9.3).

    Canonical seat: ``{handle, domain, label_affinity, labels, thread_id,
    model_stack_id, role}``. Per the CEO clarification, ``label_affinity[]`` is
    the canonical seat label list and ``labels`` stays a compatible alias:
    input is read from ``label_affinity`` first (canonical wins when both are
    supplied) and falling back to ``labels``; the normalized output exposes
    both keys carrying the same normalized list.

    Returns ``None`` when the entry is unusable on a permissive read (non-dict,
    handleless, or a duplicate handle/thread id); ``strict=True`` raises
    ``ValueError`` instead — duplicate normalized handles, duplicate thread ids
    and handleless seats are rejected there. ``seen_handles`` /
    ``seen_thread_ids`` (mutable sets) track accepted values so sibling seats
    are deduped against them. ``fallback_stack_id`` is the Pack's own stack,
    used when the seat does not name one.
    """
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("domain_alphas entries must be JSON objects")
        return None
    handle = _normalize_handle(raw.get("handle"), strict=strict)
    if not handle:
        if strict:
            raise ValueError("Every domain_alphas entry requires a handle")
        return None
    if seen_handles is not None and handle in seen_handles:
        if strict:
            raise ValueError(f"Duplicate domain alpha handle '{handle}'")
        return None
    thread_id = _clean_str(raw.get("thread_id") or "", 240) or None
    if thread_id and seen_thread_ids is not None and thread_id in seen_thread_ids:
        if strict:
            raise ValueError(f"Duplicate domain alpha thread_id '{thread_id}'")
        return None
    domain = _normalize_domain(raw.get("domain"), strict=strict)
    # CEO clarification: ``label_affinity`` is canonical, ``labels`` the
    # compatible alias; canonical wins when both are supplied.
    raw_labels = raw.get("label_affinity")
    if raw_labels is None:
        raw_labels = raw.get("labels")
    labels = _normalize_label_affinity(raw_labels, strict=strict)
    stack_id = _normalize_model_stack_id(
        raw.get("model_stack_id") or fallback_stack_id, strict=strict
    )
    role = _normalize_domain_alpha_role(raw.get("role"), strict=strict)
    seat = {
        "handle": handle,
        "domain": domain,
        "label_affinity": labels,
        "labels": list(labels),
        "thread_id": thread_id,
        "model_stack_id": stack_id,
        "role": role,
    }
    # wp-bl9.3 (M2): the durable stack-cutover state rides on the seat record
    # and survives normalization/reloads. A valid state keeps its fields; an
    # absent/unknown state omits them entirely (legacy seats carry nothing).
    cutover_state = str(raw.get("cutover_state") or "").strip().lower()
    if cutover_state in SEAT_CUTOVER_STATES:
        seat["cutover_state"] = cutover_state
        cutover_stack = _clean_str(raw.get("cutover_stack_id") or "", 80)
        if cutover_stack:
            seat["cutover_stack_id"] = cutover_stack
        cutover_at = _clean_str(raw.get("cutover_updated_at") or "", 48)
        if cutover_at:
            seat["cutover_updated_at"] = cutover_at
    if seen_handles is not None:
        seen_handles.add(handle)
    if thread_id and seen_thread_ids is not None:
        seen_thread_ids.add(thread_id)
    return seat


def _normalize_domain_alpha_list(raw, *, strict=False, fallback_stack_id="") -> list:
    """Coerce a raw ``domain_alphas`` value into the canonical seat list.

    Strict mode rejects non-list values, duplicate handles/thread ids,
    handleless seats and (checked by the caller against ``default_alpha``)
    invalid default references. Permissive mode skips unusable entries so a
    legacy or corrupt record still loads safely.
    """
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        if strict:
            raise ValueError("domain_alphas must be a list")
        return []
    seats: list = []
    seen_handles: set = set()
    seen_thread_ids: set = set()
    for raw_seat in raw:
        if len(seats) >= MAX_DOMAIN_ALPHAS_PER_PACK:
            if strict:
                raise ValueError(
                    f"domain_alphas exceeds the maximum of {MAX_DOMAIN_ALPHAS_PER_PACK} seats"
                )
            break
        seat = _normalize_domain_alpha_seat(
            raw_seat,
            strict=strict,
            fallback_stack_id=fallback_stack_id,
            seen_handles=seen_handles,
            seen_thread_ids=seen_thread_ids,
        )
        if seat is not None:
            seats.append(seat)
    return seats


def _pack_seats(pack) -> list:
    """The registered domain-Alpha seats of a Pack (always a list; never raises).

    Tolerates corrupt records: anything that is not a list of dicts reads as
    no seats, so permissive paths never trip over bad data (wp-bl9.3).
    """
    seats = pack.get("domain_alphas") if isinstance(pack, dict) else None
    if not isinstance(seats, list):
        return []
    return [s for s in seats if isinstance(s, dict)]


def _resolve_pack_default_seat_handle(declared_default, lead_handle, seats) -> str:
    """Deterministically resolve the default-seat handle for a Pack (wp-bl9.3).

    Rules, in order (always deterministic; never derived from profiles or
    any other untrusted field, and never granting authority):

    1. ``declared_default`` (the Pack's ``default_alpha``) when it names a
       registered seat handle.
    2. ``lead_handle`` (the Pack's ``lead_alpha_handle``) when it names a
       registered seat — legacy continuity: the lead mirror picks the default.
    3. Otherwise the first seat in registration order.

    Returns ``""`` when ``seats`` is empty (the caller keeps the legacy lead
    fields, which stay the source of truth for a single-Alpha Pack).
    """
    if not seats:
        return ""
    declared = _normalize_handle(declared_default)
    if declared and any(s.get("handle") == declared for s in seats):
        return declared
    lead = _normalize_handle(lead_handle)
    if lead and any(s.get("handle") == lead for s in seats):
        return lead
    return str(seats[0].get("handle") or "")


def _enforce_seat_stack_readonly(existing_seats, raw_seats, pack_stack):
    """Enforce read-only nested ``model_stack_id`` on a roster (seat) edit.

    wp-bl9.3 CEO clarification: model stacks are human-gated — the Den Lead
    authorization rejects direct ``model_stack_id`` writes on project/Pack
    patches and routes stack changes through the proposal flow — so a roster
    edit must not be able to smuggle a stack switch through seat entries.
    Rules:

    * A seat whose handle matches a registered seat keeps its stored stack:
      omitting ``model_stack_id`` inherits it (never the Pack fallback), and
      supplying an equal value is a no-op echo (UI round-trips pass).
    * A new seat inherits the Pack stack: omitting ``model_stack_id`` uses
      the fallback, supplying an equal value is a no-op.
    * Supplying a different value raises ``ValueError``. Write paths call
      this before anything is mutated or persisted, so a rejection is atomic.

    Returns a new list of seat entries (shallow copies — the caller's payload
    is never mutated). Non-dict entries pass through untouched for the strict
    normalizer to reject; shape/role/handle validation stays there too.
    Seat stacks remain inert registration metadata — this guard closes the
    write path, it does not create a new privilege.
    """
    if not isinstance(raw_seats, (list, tuple)):
        # Shape rejection (non-list) belongs to the strict normalizer.
        return raw_seats
    stored_stack: dict = {}
    stored_cutover: dict = {}
    for seat in existing_seats:
        handle = _normalize_handle(seat.get("handle"))
        if handle:
            stored_stack[handle] = _normalize_model_stack_id(
                seat.get("model_stack_id") or pack_stack
            )
            # wp-bl9.3 (M2): the durable cutover state is system-managed — a
            # roster edit carries the stored fields forward (a pending/failed
            # cutover is never silently dropped) and the normalizer re-validates.
            cutover_state = str(seat.get("cutover_state") or "").strip().lower()
            if cutover_state in SEAT_CUTOVER_STATES:
                fields = {"cutover_state": cutover_state}
                cutover_stack = _clean_str(seat.get("cutover_stack_id") or "", 80)
                if cutover_stack:
                    fields["cutover_stack_id"] = cutover_stack
                cutover_at = _clean_str(seat.get("cutover_updated_at") or "", 48)
                if cutover_at:
                    fields["cutover_updated_at"] = cutover_at
                stored_cutover[handle] = fields
    fallback = _normalize_model_stack_id(pack_stack)
    out: list = []
    for raw_seat in raw_seats:
        if not isinstance(raw_seat, dict):
            out.append(raw_seat)
            continue
        entry = dict(raw_seat)
        handle = _normalize_handle(entry.get("handle"))
        # wp-bl9.3 (M2): cutover fields are never taken from a client payload.
        for _cutover_field in ("cutover_state", "cutover_stack_id", "cutover_updated_at"):
            entry.pop(_cutover_field, None)
        if handle and handle in stored_cutover:
            entry.update(stored_cutover[handle])
        if handle:
            supplied = entry.get("model_stack_id")
            if supplied is not None and str(supplied).strip():
                supplied_norm = _normalize_model_stack_id(supplied)
                if handle in stored_stack:
                    if supplied_norm != stored_stack[handle]:
                        raise ValueError(
                            f"model_stack_id for domain alpha '{handle}' is read-only on "
                            f"roster edits (registered stack: '{stored_stack[handle]}'); "
                            "change model stacks through the Pack stack / stack proposal flow"
                        )
                elif supplied_norm != fallback:
                    raise ValueError(
                        f"new domain alpha seats inherit the Pack model stack on roster "
                        f"edits; got '{supplied_norm}' (expected '{fallback}'); "
                        "model_stack_id is read-only here"
                    )
            elif handle in stored_stack:
                # Omitted: inherit the registered stack, not the Pack fallback.
                entry["model_stack_id"] = stored_stack[handle]
            # A new seat with no supplied stack stays absent: the normalizer
            # applies the Pack fallback, which equals the expected value.
        out.append(entry)
    return out


def _enforce_packs_rewrite_seat_stacks(proj, raw_packs):
    """Pin nested seat stacks on a whole-``packs`` rewrite of a project (wp-bl9.3).

    ``update_project`` accepts a full ``packs`` payload, which would otherwise
    be a second surface for smuggling a stack switch through roster entries.
    Each payload Pack that rewrites a stored Pack (matched by id, slug or
    legacy slug via :func:`get_project_pack`) gets its seat entries passed
    through :func:`_enforce_seat_stack_readonly` against the stored seats.
    Payload Packs that match no stored Pack are new registrations and keep
    the registration-path semantics of :func:`add_project_pack`.

    Returns a new packs list when any stored Pack's roster edit needed
    enforcement, else ``None`` (the caller keeps the payload list untouched).
    Raises ``ValueError`` on a smuggled stack switch; nothing is persisted.
    """
    out: list | None = None
    for i, raw_pack in enumerate(raw_packs):
        if not isinstance(raw_pack, dict) or "domain_alphas" not in raw_pack:
            continue
        ref = str(raw_pack.get("id") or raw_pack.get("slug") or "").strip()
        if not ref:
            continue
        target = get_project_pack(proj, ref)
        if target is None:
            continue  # unmatched: a new Pack registration, not a roster edit
        pack_stack = _normalize_model_stack_id(
            raw_pack.get("model_stack_id") or target.get("model_stack_id")
        )
        enforced = _enforce_seat_stack_readonly(
            _pack_seats(target), raw_pack.get("domain_alphas"), pack_stack
        )
        entry = dict(raw_pack)
        entry["domain_alphas"] = enforced
        if out is None:
            out = list(raw_packs)
        out[i] = entry
    return out


def _normalize_legacy_slugs(val, *, exclude_slug="") -> list:
    """Coerce legacy slug aliases (list/tuple/comma string) to unique normalized slugs."""
    if val is None:
        items = []
    elif isinstance(val, str):
        items = val.split(",")
    elif isinstance(val, (list, tuple, set, frozenset)):
        items = list(val)
    else:
        items = []
    exclude = str(exclude_slug or "").strip().lower()
    slugs: list = []
    for item in items:
        slug = _normalize_explicit_slug(item)
        if not slug or slug in RESERVED_PROJECT_SLUGS or slug == exclude or slug in slugs:
            continue
        slugs.append(slug)
        if len(slugs) >= 32:
            break
    return slugs


def _normalize_pack_record(
    raw, *, idx=0, strict=False, used_pack_ids=None, used_pack_slugs=None, fallback_color=None
):
    """Coerce a raw Pack dict into the canonical v3 shape.

    ``used_pack_ids`` (a mutable set) and ``used_pack_slugs`` (a mutable list)
    receive the resolved id/slug so sibling Packs are deduped against them.
    """
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("pack must be a JSON object")
        return None

    name = _clean_str(raw.get("name") or "", 80)
    stack_id = _normalize_model_stack_id(raw.get("model_stack_id"), strict=strict)
    raw_slug = raw.get("slug")
    explicit_slug = ""
    if raw_slug is not None and str(raw_slug).strip():
        explicit_slug = _normalize_explicit_slug(raw_slug)
        if not explicit_slug and strict:
            raise ValueError(f"Invalid pack slug '{raw_slug}'")
    slug_base = explicit_slug or _slugify(name or stack_id, f"pack-{idx + 1}")
    if used_pack_slugs is not None:
        slug = _unique_slug(slug_base, used_pack_slugs)
        used_pack_slugs.append(slug)
    else:
        slug = slug_base

    pack_id = _clean_pack_id(raw.get("id"))
    if pack_id and strict and used_pack_ids is not None and pack_id in used_pack_ids:
        raise ValueError(f"Pack id already exists: {pack_id}")
    if not pack_id:
        pack_id = f"pack_{slug}"
    if used_pack_ids is not None:
        n = 2
        while pack_id in used_pack_ids:
            suffix = f"-{n}"
            pack_id = f"pack_{slug[: max(1, 64 - len(suffix))]}{suffix}"
            n += 1
        used_pack_ids.add(pack_id)

    if fallback_color:
        color = _normalize_color(raw.get("color"), fallback_color)
    else:
        color = _normalize_color(raw.get("color"))

    # wp-bl9.3: registered domain-Alpha seats. A Pack that registers seats
    # mirrors its default seat onto ``lead_alpha_handle`` / ``lead_thread_id``
    # (exact mirrors); a legacy single-Alpha Pack (no seats) keeps its lead
    # fields as the source of truth, so it loads with no migration.
    seats = _normalize_domain_alpha_list(raw.get("domain_alphas"), strict=strict, fallback_stack_id=stack_id)
    declared_default = _normalize_handle(raw.get("default_alpha"), strict=strict)
    lead_handle = _normalize_handle(raw.get("lead_alpha_handle"), strict=strict)
    lead_thread = _clean_str(raw.get("lead_thread_id") or "", 240) or None
    if declared_default and not any(s.get("handle") == declared_default for s in seats):
        if strict:
            raise ValueError(
                f"default_alpha '{declared_default}' does not match any registered domain alpha"
            )
        # Permissive read: an unreferenced default falls back deterministically
        # (lead-handle match, then first seat) instead of poisoning the record.
        declared_default = None
    if seats:
        default_handle = _resolve_pack_default_seat_handle(declared_default, lead_handle, seats)
        default_seat = next((s for s in seats if s.get("handle") == default_handle), seats[0])
        lead_handle = default_seat.get("handle")
        lead_thread = default_seat.get("thread_id")
        default_alpha_out = default_seat.get("handle")
    else:
        default_alpha_out = None

    # wp-bl9.4: the exhaustion window markers survive normalization/reload so
    # the recovery engine can still tell which window reset after a restart.
    exhausted_window_raw = str(raw.get("exhausted_window") or "").strip().lower()
    exhausted_window_out = exhausted_window_raw if exhausted_window_raw in _EXHAUSTED_WINDOWS else None

    return {
        "id": pack_id,
        "slug": slug,
        "name": name or slug,
        "color": color,
        "model_stack_id": stack_id,
        "lead_alpha_handle": lead_handle,
        "lead_thread_id": lead_thread,
        "domain_alphas": [dict(s) for s in seats],
        "default_alpha": default_alpha_out,
        "state": _normalize_pack_state(raw.get("state"), strict=strict),
        "priority": _coerce_int(raw.get("priority"), idx + 1, 1, 99),
        "concurrency_cap": _coerce_int(raw.get("concurrency_cap"), 3, 1, 50),
        "label_affinity": _normalize_label_affinity(raw.get("label_affinity"), strict=strict),
        "legacy_slugs": _normalize_legacy_slugs(raw.get("legacy_slugs")),
        "exhausted_window": exhausted_window_out,
        "exhausted_resets_at": _clean_str(raw.get("exhausted_resets_at") or "", 80) or None,
        # wp-4y0.47: an explicit auto-exhaustion timestamp is recovery evidence,
        # so it must survive normalization/reload like the window markers do.
        "quota_exhausted_at": _clean_str(raw.get("quota_exhausted_at") or "", 80) or None,
    }


def _select_primary_pack(packs, primary_pack_id=None):
    """Pick the Pack that owns the project's top-level mirrors.

    Preference: the explicit ``primary_pack_id`` while it is ``active``, then the
    lowest-priority ``active`` Pack, then the explicit id regardless of state,
    then finally the lowest-priority Pack.
    """
    if not isinstance(packs, list) or not packs:
        return None

    def _rank(entry):
        idx, pack = entry
        try:
            prio = int(pack.get("priority"))
        except (TypeError, ValueError):
            prio = 99
        return (prio, idx)

    if primary_pack_id:
        for idx, pack in enumerate(packs):
            if pack.get("id") == primary_pack_id and pack.get("state") == "active":
                return pack
    active = [entry for entry in enumerate(packs) if entry[1].get("state") == "active"]
    if active:
        return min(active, key=_rank)[1]
    if primary_pack_id:
        for pack in packs:
            if pack.get("id") == primary_pack_id:
                return pack
    return min(enumerate(packs), key=_rank)[1]


def _pack_has_lead(pack) -> bool:
    """True when a Pack can seat a Lead Alpha (wp-4y0.41 auto-failover guard).

    A Pack is seatless when its ``lead_thread_id`` is empty AND no
    ``lead_alpha_handle`` is configured: promoting it would strand the
    project's auto-resume on a null-lead seat that cannot boot a Lead Alpha.
    """
    if not isinstance(pack, dict):
        return False
    return bool(str(pack.get("lead_thread_id") or "").strip()) or bool(
        str(pack.get("lead_alpha_handle") or "").strip()
    )


def _pack_auto_exhaustion_evidence(pack) -> bool:
    """True when a Pack carries recorded *automatic* exhaustion evidence (wp-4y0.47).

    Only Packs the quota lifecycle drained by themselves may auto-recover to
    ``standby`` or be auto-promoted as a failover target: the Pack is currently
    ``quota_exhausted``, carries an automatic window marker (``five_hour`` /
    ``seven_day`` / ``spend_guard`` — never the ``manual`` soft-drain marker),
    or records a ``quota_exhausted_at`` timestamp. The failover engine writes
    that stamp for BOTH drain shapes it produces: the exhausted drain (with a
    window marker) and the quota-threshold drain (peaked at the threshold but
    not exhausted, so no window marker exists). A manually drained Pack
    (``draining`` without markers) is a human decision and stays parked until a
    human re-seats it.
    """
    if not isinstance(pack, dict):
        return False
    if str(pack.get("state") or "").strip().lower() == "quota_exhausted":
        return True
    window = str(pack.get("exhausted_window") or "").strip().lower()
    if window in _AUTO_EXHAUSTED_WINDOWS:
        return True
    return bool(str(pack.get("quota_exhausted_at") or "").strip())


def _sync_project_pack_mirrors(project: dict) -> dict:
    """Mirror the primary Pack's seat/stack onto the project's top-level fields.

    Also (re)mmaps each Pack's ``lead_thread_id`` and every registered
    domain-Alpha seat thread (wp-bl9.3) in ``thread_packs`` so live sessions
    can be attributed to the Pack that seats them.
    """
    packs = project.get("packs") or []
    primary = _select_primary_pack(packs, project.get("primary_pack_id"))
    if primary is None:
        return project
    project["primary_pack_id"] = primary.get("id")
    # Mirror the Pack's stack verbatim (a Pack may legitimately be "auto"); only
    # the defensive empty fallback resolves through the provider-agnostic helper.
    project["model_stack_id"] = primary.get("model_stack_id") or get_default_model_stack_id()
    project["lead_alpha_handle"] = primary.get("lead_alpha_handle")
    project["lead_thread_id"] = primary.get("lead_thread_id")
    thread_packs = project.get("thread_packs")
    if not isinstance(thread_packs, dict):
        thread_packs = {}
    for pack in packs:
        if pack.get("lead_thread_id"):
            thread_packs[pack["lead_thread_id"]] = pack["id"]
        # wp-bl9.3: every registered seat thread is attributed to its Pack
        # (the lead-mirror line above already covers the default seat).
        for seat in _pack_seats(pack):
            seat_tid = str(seat.get("thread_id") or "").strip()
            if seat_tid:
                thread_packs[seat_tid] = pack["id"]
    project["thread_packs"] = thread_packs
    return project


def _map_registered_seat_threads(project_id: str, packs, thread_projects: dict) -> None:
    """Register every registered seat thread's project attribution (wp-bl9.3).

    A seat thread belongs to the project that registers it: mutate
    ``thread_projects`` in place so ``thread_id -> project_id`` never goes
    stale for a registered seat. Pack attribution itself lives in the
    per-project ``thread_packs`` map, kept in step by
    :func:`_sync_project_pack_mirrors`.
    """
    if not isinstance(thread_projects, dict):
        return
    for pack in packs or []:
        if not isinstance(pack, dict):
            continue
        for seat in _pack_seats(pack):
            tid = str(seat.get("thread_id") or "").strip()
            if tid:
                thread_projects[tid] = project_id


# ---------------------------------------------------------------------------
# Multi-Pack failover engine, label-affinity routing & worktree naming (wp-x0m)
# ---------------------------------------------------------------------------

#: Canonical platform ids a Pack can resolve to.
VALID_PACK_PLATFORMS = ("claude", "antigravity", "codex", "openrouter", "local")

#: Platforms with no subscription quota cap (pay-as-you-go / $0 local GPU).
UNCAPPED_PACK_PLATFORMS = ("openrouter", "local")

_PACK_PLATFORM_DEFAULT_LABELS = {
    "claude": "Claude Code",
    "antigravity": "Antigravity (Gemini)",
    "codex": "Codex (OpenAI)",
    "openrouter": "Pay-as-you-go API",
    "local": "Local GPU ($0)",
}


def _platform_from_hint(text) -> str:
    """Map a free-form model/provider hint onto a canonical platform id (or ``""``)."""
    token = str(text or "").strip().lower()
    if not token:
        return ""
    if any(k in token for k in ("antigravity", "gemini", "neon")):
        return "antigravity"
    if any(k in token for k in ("codex", "gpt", "openai")):
        return "codex"
    if any(k in token for k in ("local", "basalt", "vllm", "qwen")):
        return "local"
    if "openrouter" in token:
        return "openrouter"
    return ""


def _default_platform_fallback() -> str:
    """Platform to assume when no hint matches a Pack's stack id (wp-4y0.70).

    Resolves from config/env/detected provider CLIs via the sibling resolver;
    returns the neutral ``"auto"`` when there is no evidence — never a blind
    ``"claude"``. Quota maps match on platform, so ``"auto"`` simply matches
    no cap instead of silently charging Claude's quota.
    """
    try:
        import provider_defaults as _provider_defaults  # local import: sibling module, optional in isolation
        return _provider_defaults.resolve_default_platform() or "auto"
    except Exception:
        return "auto"


def infer_pack_platform(model_stack_id, *, profiles_by_id=None) -> str:
    """Resolve the canonical platform id for a Pack's ``model_stack_id``.

    When ``profiles_by_id`` carries the stack id, its ``slots.alpha`` (or
    ``provider`` / ``platform``) wins; otherwise a heuristic on the stack id
    itself is used. Returns one of :data:`VALID_PACK_PLATFORMS`, or the
    neutral ``"auto"`` when no hint and no provider evidence matches.
    """
    stack_id = str(model_stack_id or "").strip()
    profiles = profiles_by_id if isinstance(profiles_by_id, dict) else {}
    if stack_id and stack_id in profiles:
        profile = profiles.get(stack_id)
        if isinstance(profile, dict):
            slots = profile.get("slots") if isinstance(profile.get("slots"), dict) else {}
            probe = str(slots.get("alpha") or profile.get("provider") or profile.get("platform") or "").strip()
            return _platform_from_hint(probe) or _default_platform_fallback()
    return _platform_from_hint(stack_id) or _default_platform_fallback()


def _kebab_segment(val, limit=64) -> str:
    """Sanitize one path segment to lowercase ``[a-z0-9-]`` with single dashes."""
    text = re.sub(r"[^a-z0-9]+", "-", str(val or "").strip().lower())
    return re.sub(r"-{2,}", "-", text).strip("-")[:limit].strip("-")


def pack_worktree_name(pack_slug, agent_name="", bead_id="") -> str:
    """Build a filesystem-safe ``<pack-slug>-<beta>-<bead>`` worktree directory name.

    Segments are lowercased and reduced to ``[a-z0-9-]``; an ``agent_name``
    that already carries the pack prefix is not prefixed twice.
    """
    slug = _kebab_segment(pack_slug) or "default"
    agent = _kebab_segment(agent_name)
    bead = _kebab_segment(bead_id)
    if agent and (agent == slug or agent.startswith(slug + "-")):
        parts = [agent]
    elif agent:
        parts = [slug, agent]
    else:
        parts = [slug]
    if bead:
        parts.append(bead)
    return re.sub(r"-{2,}", "-", "-".join(parts)).strip("-")


def _quota_num(val):
    """Coerce a quota percentage to ``float`` (or ``None``); bools are never numbers."""
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


#: wp-bl9.4: the quota windows a Pack can be exhausted in (stored on the Pack
#: record when the failover engine drains an exhausted primary, so the recovery
#: path can tell *which* window reset and when).
_EXHAUSTED_WINDOWS = ("five_hour", "seven_day", "spend_guard", "manual")

#: wp-4y0.47: the subset of ``_EXHAUSTED_WINDOWS`` that records an *automatic*
#: quota exhaustion. ``"manual"`` marks a human decision and is never
#: auto-recovery / auto-promotion evidence.
_AUTO_EXHAUSTED_WINDOWS = ("five_hour", "seven_day", "spend_guard")

#: wp-bl9.5: the ``trigger`` values the quota engine writes on a
#: ``pack_failover`` audit event. A most-recent event carrying any other
#: trigger (``manual`` is the API default) is an intentional human switch
#: that automatic priority failback must never silently override.
AUTO_FAILOVER_TRIGGERS = frozenset({"auto_failover", "auto_failback"})

#: wp-bl9.5: session statuses that count as "busy" for the failback deferral
#: guard — a Pack switch must not interrupt an in-flight turn. Mirrors
#: ``pack_failover._ACTIVE_THREAD_STATUSES`` (projects.py cannot import
#: pack_failover: the import would be circular).
_ACTIVE_SESSION_STATUSES = frozenset(
    {"running", "busy", "working", "thinking", "active", "in_progress", "streaming", "waiting", "queued"}
)


def _parse_iso_ts(val):
    """Parse an ISO-8601 timestamp (``Z`` or numeric offset) into an aware UTC ``datetime``.

    Naive timestamps are read as UTC. Returns ``None`` for empty/unparseable
    input so callers can fail safe instead of raising.
    """
    text = str(val or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


def _parse_ts(val):
    """Coerce an ISO-8601 string, epoch number or ``datetime`` into an aware UTC ``datetime``.

    Returns ``None`` (never raises) when the value is missing or unparseable.
    """
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, datetime.datetime):
        parsed = val
    elif isinstance(val, (int, float)):
        try:
            parsed = datetime.datetime.fromtimestamp(float(val), datetime.timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        text = str(val).strip()
        if not text:
            return None
        parsed = _parse_iso_ts(text)
        if parsed is None:
            try:
                parsed = datetime.datetime.fromtimestamp(float(text), datetime.timezone.utc)
            except (ValueError, OverflowError, OSError):
                return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


def _resolve_now_dt(now=None):
    """Aware UTC ``datetime`` for ``now`` (ISO string, epoch seconds, ``datetime``).

    ``None`` / unparseable values fall back to the current UTC time.
    """
    return _parse_ts(now) or datetime.datetime.now(datetime.timezone.utc)


def _resolve_pack_quota(
    pack, *, pack_quotas=None, spend_guard=None, profiles_by_id=None, threshold_pct=90, now=None
) -> dict:
    """Resolve one Pack's live quota snapshot into the canonical dict.

    Reads ``pack_quotas`` (keyed by pack id, ``model_stack_id`` or canonical
    platform) first, then the spend-guard ``priority_chain`` / ``provider_quotas``
    entry for the Pack's platform. ``local`` and ``openrouter`` packs carry no
    quota cap unless a source explicitly says otherwise, so they always read as
    healthy and uncapped.

    wp-bl9.4: a stale ``state == "quota_exhausted"`` marker no longer poisons the
    snapshot once live quota has recovered — ``recovery_eligible`` reports that
    case (hysteresis at ``threshold - 15%``, or a passed ``exhausted_resets_at``),
    and ``exhausted_window`` / ``exhausted_resets_at`` say *which* window
    exhausted the Pack and when it resets. ``now`` (ISO string, epoch seconds or
    ``datetime``) makes reset-time recovery deterministic for tests.
    """
    pack_d = pack if isinstance(pack, dict) else {}
    platform = infer_pack_platform(pack_d.get("model_stack_id"), profiles_by_id=profiles_by_id)
    pack_id = str(pack_d.get("id") or "").strip()
    stack_id = str(pack_d.get("model_stack_id") or "").strip()
    slug = str(pack_d.get("slug") or "").strip()
    pack_state = str(pack_d.get("state") or "").strip().lower()

    threshold = _coerce_int(threshold_pct, 90, 1, 100)
    quotas_map = pack_quotas if isinstance(pack_quotas, dict) else {}
    sg = spend_guard if isinstance(spend_guard, dict) else {}
    now_dt = _resolve_now_dt(now)

    candidates: list = []
    for key in (pack_id, stack_id, slug, platform):
        if key and key in quotas_map and isinstance(quotas_map[key], dict):
            candidates.append(quotas_map[key])
    chain = sg.get("priority_chain")
    if isinstance(chain, list):
        for entry in chain:
            if not isinstance(entry, dict):
                continue
            entry_pid = str(entry.get("pack_id") or "")
            entry_platform = str(entry.get("platform") or "")
            if (pack_id and entry_pid == pack_id) or (slug and entry_pid == slug) or (entry_platform and entry_platform == platform):
                candidates.append(entry)
                break
    provider_quotas = sg.get("provider_quotas")
    if isinstance(provider_quotas, dict) and isinstance(provider_quotas.get(platform), dict):
        candidates.append(provider_quotas[platform])

    raw = candidates[0] if candidates else {}
    if not raw:
        # Fall back to the spend-guard headline numbers for the active platform.
        active_platform = str(sg.get("active_platform") or "").strip()
        exhausted_platforms = {str(x or "").strip() for x in (sg.get("exhausted_platforms") or [])}
        if platform == active_platform or platform in exhausted_platforms:
            raw = {
                "five_hour_pct": sg.get("daily_pct"),
                "seven_day_pct": sg.get("weekly_pct"),
                "peak_pct": sg.get("peak_pct"),
                "exhausted": _coerce_bool(sg.get("limit_reached"), False),
                "source_label": sg.get("active_platform_label"),
                # wp-bl9.4: the spend-guard fallback carries the same window resets.
                "five_hour_resets_at": sg.get("five_hour_resets_at"),
                "seven_day_resets_at": sg.get("seven_day_resets_at"),
            }

    five_hour = _quota_num(raw.get("five_hour_pct"))
    seven_day = _quota_num(raw.get("seven_day_pct"))
    peak = _quota_num(raw.get("peak_pct"))
    if peak is None:
        peaks = [p for p in (five_hour, seven_day) if p is not None]
        peak = max(peaks) if peaks else None
    quota_live = bool(raw.get("quota_live", raw.get("live_available", False)))
    # wp-bl9.4: window reset timestamps (ISO-8601 strings), propagated from the
    # quota source or the spend-guard headline numbers.
    five_hour_resets_at = _clean_str(raw.get("five_hour_resets_at") or "", 80) or None
    seven_day_resets_at = _clean_str(raw.get("seven_day_resets_at") or "", 80) or None

    raw_cap = raw.get("has_quota_cap")
    if isinstance(raw_cap, bool):
        has_cap = raw_cap
    elif raw_cap is None:
        has_cap = platform not in UNCAPPED_PACK_PLATFORMS
    else:
        has_cap = _coerce_bool(raw_cap, platform not in UNCAPPED_PACK_PLATFORMS)

    source_label = _clean_str(
        raw.get("source_label") or raw.get("quota_source_label") or raw.get("source") or "", 120
    ) or _PACK_PLATFORM_DEFAULT_LABELS.get(platform, platform)

    # wp-bl9.4: ``live_exhausted`` is what the quota sources say *right now*;
    # the stale ``quota_exhausted`` state marker is handled separately below so
    # a recovered Pack stops reading as exhausted.
    live_exhausted = _coerce_bool(raw.get("exhausted"), False)
    if has_cap and peak is not None and peak >= 100.0:
        live_exhausted = True
    exhausted_platforms = {str(x or "").strip() for x in (sg.get("exhausted_platforms") or [])}
    if platform in exhausted_platforms or (
        str(sg.get("active_platform") or "").strip() == platform
        and _coerce_bool(sg.get("limit_reached"), False)
    ):
        live_exhausted = True
    if not has_cap:
        # Uncapped runtimes (local GPU / pay-as-you-go) read as healthy with $0 usage.
        peak = 0.0 if peak is None else peak

    # wp-bl9.4: hysteresis + reset-time recovery. A Pack marked
    # ``quota_exhausted``/``draining`` becomes recovery-eligible once live quota
    # sits below ``threshold - 15%`` (hysteresis floor), or its recorded
    # ``exhausted_resets_at`` has passed and quota is below the trigger
    # threshold. Uncapped Packs are always eligible (no cap to recover past).
    recovery_threshold = max(1, threshold - 15)
    stored_reset_dt = _parse_iso_ts(pack_d.get("exhausted_resets_at"))
    recorded_reset_passed = stored_reset_dt is not None and stored_reset_dt <= now_dt
    recovery_eligible = bool(
        pack_state in ("quota_exhausted", "draining")
        and quota_live
        and not live_exhausted
        and (
            (not has_cap)
            or (peak is not None and peak < float(recovery_threshold))
            or (recorded_reset_passed and (peak is None or peak < float(threshold)))
        )
    )

    exhausted = bool(live_exhausted)
    if pack_state == "quota_exhausted" and not recovery_eligible:
        exhausted = True

    threshold_hit = bool(exhausted) or (
        has_cap and peak is not None and peak >= float(threshold)
    )
    warning_floor = max(75, threshold - 10)
    warning = bool(threshold_hit) or (has_cap and peak is not None and peak >= float(warning_floor))
    healthy = not exhausted and not threshold_hit
    if exhausted:
        status = "exhausted"
    elif threshold_hit:
        status = "threshold"
    elif warning:
        status = "warning"
    elif not has_cap:
        status = "uncapped"
    else:
        status = "healthy"

    # wp-bl9.4: which window exhausted the Pack, and when that window resets.
    if not exhausted:
        exhausted_window = None
    elif seven_day is not None and seven_day >= 100.0:
        exhausted_window = "seven_day"
    elif five_hour is not None and five_hour >= 100.0:
        exhausted_window = "five_hour"
    elif live_exhausted:
        if (
            five_hour is not None
            and (seven_day is None or five_hour >= seven_day)
            and five_hour >= float(threshold)
        ):
            exhausted_window = "five_hour"
        elif seven_day is not None and seven_day >= float(threshold):
            exhausted_window = "seven_day"
        else:
            exhausted_window = "spend_guard"
    else:
        # Stale ``quota_exhausted`` marker with no live exhaustion signal: keep
        # whatever window the record stored, else fall back to ``manual``.
        stored_window = str(pack_d.get("exhausted_window") or "").strip().lower()
        exhausted_window = stored_window if stored_window in _EXHAUSTED_WINDOWS else "manual"
    if exhausted_window == "five_hour":
        exhausted_resets_at = five_hour_resets_at
    elif exhausted_window == "seven_day":
        exhausted_resets_at = seven_day_resets_at
    else:
        exhausted_resets_at = (
            five_hour_resets_at
            or seven_day_resets_at
            or (_clean_str(pack_d.get("exhausted_resets_at") or "", 80) or None)
        )

    return {
        "platform": platform,
        "quota_live": quota_live,
        "source_label": source_label,
        "five_hour_pct": five_hour,
        "seven_day_pct": seven_day,
        "peak_pct": peak,
        "five_hour_resets_at": five_hour_resets_at,
        "seven_day_resets_at": seven_day_resets_at,
        "has_quota_cap": has_cap,
        "exhausted": bool(exhausted),
        "live_exhausted": bool(live_exhausted),
        "recovery_eligible": recovery_eligible,
        "exhausted_window": exhausted_window,
        "exhausted_resets_at": exhausted_resets_at,
        "threshold_hit": threshold_hit,
        "warning": warning,
        "healthy": healthy,
        "status": status,
    }


# --- provenance / temp-cwd helpers (wp-4y0.31) ---------------------------------

#: Path segments that mark an OS temp / test sandbox directory (case-insensitive).
_TEMP_CWD_SEGMENTS = frozenset({"temp", "creatortemp"})
#: Path-segment prefixes of pytest ``basetemp`` trees and Gate-0 / background-task
#: smoke-restart directories.
_TEMP_CWD_SEGMENT_PREFIXES = ("pytest-of-", "bgtasks-restart-")
#: ``tempfile.mkdtemp``-style random segments: ``tmp`` + at least 6 random chars
#: (e.g. ``tmp3x7k9qa`` on POSIX and Windows alike).
_TEMP_TMP_SEGMENT_RE = re.compile(r"^tmp[a-z0-9_]{6,}$")


def is_temp_or_test_cwd(cwd) -> bool:
    """True when ``cwd`` points inside an OS temp / pytest / smoke-test directory.

    Used to stamp provenance (``origin``) on project records and by the janitor's
    leaked-project sweeper. Detects Windows ``AppData\\Local\\Temp`` (including
    ``CreatorTemp``), POSIX ``/tmp/`` and ``/var/folders/`` trees, pytest
    ``basetemp`` trees (``pytest-of-<user>``), Gate-0 / background-task smoke
    directories (``bgtasks-restart-*``) and ``tempfile.mkdtemp``-style
    ``tmpXXXXXX`` segments. An empty cwd is never temp: virtual projects such as
    "Media Server" keep their ``user`` provenance.
    """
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
        if low in _TEMP_CWD_SEGMENTS:
            return True
        if low.startswith(_TEMP_CWD_SEGMENT_PREFIXES):
            return True
        if _TEMP_TMP_SEGMENT_RE.match(low):
            return True
    return False


def _normalize_project_record(
    item, *, idx=0, strict=False, used_slugs=None, palette_default=None, auto_detect_presets=False
):
    """Coerce a raw project dict into the canonical v3 shape (with Packs).

    ``strict=True`` raises ``ValueError`` on invalid user input; ``strict=False``
    coerces whatever is on disk into a usable record. ``auto_detect_presets=True``
    seeds ``permission_delegation.presets`` from ``root_cwd`` when the caller did
    not supply presets explicitly (used by ``create_project``).
    """
    if not isinstance(item, dict):
        if strict:
            raise ValueError("project must be a JSON object")
        return None
    pid = _clean_project_id(item.get("id"))
    if not pid:
        if strict:
            raise ValueError("Invalid project id")
        return None

    name = _clean_str(item.get("name") or item.get("slug") or pid, 80) or pid
    if strict and not _clean_str(item.get("name"), 80):
        raise ValueError("Project name is required")

    description = _clean_str(item.get("description") or "", 500)
    status = _normalize_status(item.get("status"), default="active") if strict else _coerce_status(item.get("status"))

    fallback_color = palette_default or DEFAULT_PROJECT_COLORS[idx % len(DEFAULT_PROJECT_COLORS)]
    color = _normalize_color(item.get("color"), fallback_color)

    root_raw = item.get("root_cwd")
    if root_raw is None:
        root_raw = item.get("cwd")
    if root_raw is None:
        root_raw = item.get("path")
    root_cwd = _clean_str(root_raw or "", 300)

    # Provenance (wp-4y0.31): an explicit valid ``origin`` always wins. Otherwise
    # infer: a temp/test cwd marks a leaked record (``test``); under
    # ``strict=True`` (API/UI create or update without origin) it becomes
    # ``api``; everything else (legacy records loaded from disk) defaults to
    # ``user`` so the janitor never prunes human-created projects.
    raw_origin = _clean_str(item.get("origin") or "", 32).lower()
    if raw_origin in VALID_PROJECT_ORIGINS:
        origin = raw_origin
    elif is_temp_or_test_cwd(root_cwd):
        origin = "test"
    elif strict:
        origin = "api"
    else:
        origin = "user"

    extra_dirs = _normalize_extra_dirs(item.get("extra_dirs"), strict=strict)
    isolation_mode = _normalize_isolation_mode(item.get("isolation_mode"), strict=strict)
    lead_alpha_handle = _normalize_handle(item.get("lead_alpha_handle"), strict=strict)
    lead_thread_id = _clean_str(item.get("lead_thread_id") or "", 240) or None
    model_stack_id = _normalize_model_stack_id(item.get("model_stack_id"), strict=strict)
    pending = _normalize_pending_proposal(item.get("pending_stack_proposal"))
    repo_slug = _clean_str(item.get("repo_slug") or "", 160)
    check_cmd = _clean_str(item.get("check_cmd") or "", 300)
    raw_ops_hosts = item.get("ops_health_hosts")
    ops_health_hosts: list[str] = []
    if isinstance(raw_ops_hosts, (list, tuple, set)):
        for h in raw_ops_hosts:
            hs = _clean_str(str(h or "").strip().lower().rstrip("."), 253)
            if hs and hs not in ops_health_hosts:
                ops_health_hosts.append(hs)
    elif isinstance(raw_ops_hosts, str) and raw_ops_hosts.strip():
        for h in raw_ops_hosts.split(","):
            hs = _clean_str(h.strip().lower().rstrip("."), 253)
            if hs and hs not in ops_health_hosts:
                ops_health_hosts.append(hs)
    bridge_policy = _normalize_bridge_policy(item.get("bridge_policy"), strict=strict)
    permission_delegation = _normalize_permission_delegation(
        item.get("permission_delegation"),
        root_cwd=root_cwd,
        auto_detect=auto_detect_presets,
        strict=strict,
    )

    auto_drain_ready = _normalize_auto_drain_ready(item.get("auto_drain_ready"), strict=strict)
    auto_drain_min_priority = _normalize_auto_drain_min_priority(
        item.get("auto_drain_min_priority"), strict=strict
    )
    auto_drain_cooldown_sec = _normalize_auto_drain_cooldown_sec(
        item.get("auto_drain_cooldown_sec"), strict=strict
    )

    created_at = _clean_str(item.get("created_at") or _now_iso(), 48)
    updated_at = _clean_str(item.get("updated_at") or created_at, 48)

    raw_slug = item.get("slug")
    explicit_slug = None
    if raw_slug is not None and str(raw_slug).strip():
        candidate = str(raw_slug).strip().lower()
        if not _SLUG_RE.match(candidate):
            if strict:
                raise ValueError(
                    f"Invalid project slug '{raw_slug}'; expected lowercase a-z, 0-9, '-' or '_' (max 64 chars)"
                )
            candidate = _slugify(candidate, pid.lower())
        if strict and candidate in RESERVED_PROJECT_SLUGS:
            raise ValueError(f"Project slug '{candidate}' is reserved for Den Lead")
        explicit_slug = candidate
    slug_base = explicit_slug or _slugify(name, pid.lower())
    if used_slugs is not None:
        slug = _unique_slug(slug_base, used_slugs)
        if slug != slug_base and explicit_slug is not None and strict:
            raise ValueError(f"Project slug already exists: {slug_base}")
    else:
        slug = slug_base

    # v3 Packs: every project owns at least one Pack. A v1/v2 record (or a
    # create without an explicit ``packs`` list) synthesizes one default active
    # Pack from the legacy top-level seat fields, so the mirrors and pack
    # resolution keep working with no data loss.
    raw_packs = item.get("packs")
    packs: list = []
    if isinstance(raw_packs, list) and raw_packs:
        used_pack_ids: set = set()
        used_pack_slugs: list = []
        for p_idx, raw_pack in enumerate(raw_packs):
            pack = _normalize_pack_record(
                raw_pack,
                idx=p_idx,
                strict=strict,
                used_pack_ids=used_pack_ids,
                used_pack_slugs=used_pack_slugs,
                fallback_color=fallback_color,
            )
            if pack is None:
                continue
            packs.append(pack)
    if not packs:
        stack_slug = _slugify(model_stack_id, "default")
        default_pack_id = f"pack_{stack_slug}"
        if len(default_pack_id) > 64:
            default_pack_id = f"pack_{stack_slug[: 64 - len('pack_')]}"
        packs.append(
            {
                "id": default_pack_id,
                "slug": stack_slug,
                "name": model_stack_id.replace("-", " ").replace("_", " ").title() or "Default",
                "color": color,
                "model_stack_id": model_stack_id,
                "lead_alpha_handle": lead_alpha_handle,
                "lead_thread_id": lead_thread_id,
                "state": "active",
                "priority": 1,
                "concurrency_cap": 3,
                "label_affinity": [],
                "legacy_slugs": [],
                # wp-bl9.3: shape parity — a synthesized legacy Pack carries no
                # registered seats; its lead fields stay the source of truth.
                "domain_alphas": [],
                "default_alpha": None,
            }
        )

    pack_ids = {p["id"] for p in packs}
    raw_thread_packs = item.get("thread_packs")
    thread_packs: dict = {}
    if isinstance(raw_thread_packs, dict):
        for tid, mapped_pack in raw_thread_packs.items():
            clean_tid = _clean_str(tid, 240)
            clean_pack_id = _clean_pack_id(mapped_pack)
            if clean_tid and clean_pack_id in pack_ids:
                thread_packs[clean_tid] = clean_pack_id

    legacy_slug_aliases = _normalize_legacy_slugs(item.get("legacy_slug_aliases"), exclude_slug=slug)
    pack_policy = _normalize_pack_policy(item.get("pack_policy"), strict=strict, pack_count=len(packs))
    primary_pack_id = _clean_pack_id(item.get("primary_pack_id")) or None
    if primary_pack_id not in pack_ids:
        primary_pack_id = None

    record = {
        "version": PROJECT_SCHEMA_VERSION,
        "id": pid,
        "slug": slug,
        "name": name,
        "description": description,
        "status": status,
        "origin": origin,
        "color": color,
        "root_cwd": root_cwd,
        "cwd": root_cwd,
        "extra_dirs": extra_dirs,
        "isolation_mode": isolation_mode,
        "lead_alpha_handle": lead_alpha_handle,
        "lead_thread_id": lead_thread_id,
        "model_stack_id": model_stack_id,
        "pending_stack_proposal": pending,
        "repo_slug": repo_slug,
        "check_cmd": check_cmd,
        "ops_health_hosts": ops_health_hosts,
        "bridge_policy": bridge_policy,
        "permission_delegation": permission_delegation,
        "auto_drain_ready": auto_drain_ready,
        "auto_drain_min_priority": auto_drain_min_priority,
        "auto_drain_cooldown_sec": auto_drain_cooldown_sec,
        "packs": packs,
        "pack_policy": pack_policy,
        "primary_pack_id": primary_pack_id,
        "legacy_slug_aliases": legacy_slug_aliases,
        "thread_packs": thread_packs,
        "created_at": created_at,
        "updated_at": updated_at,
    }
    return _sync_project_pack_mirrors(record)


def _normalize_state(raw) -> dict:
    data = raw if isinstance(raw, dict) else {}
    raw_projects = data.get("projects") if isinstance(data.get("projects"), list) else []
    raw_map = data.get("thread_projects") if isinstance(data.get("thread_projects"), dict) else {}
    projects = []
    seen_ids = set()
    used_slugs = []
    for idx, item in enumerate(raw_projects):
        if not isinstance(item, dict):
            continue
        pid = _clean_project_id(item.get("id"))
        if not pid or pid in seen_ids:
            continue
        record = _normalize_project_record(item, idx=idx, strict=False, used_slugs=used_slugs)
        if record is None:
            continue
        seen_ids.add(pid)
        used_slugs.append(record.get("slug") or "")
        projects.append(record)
    thread_projects = {}
    for tid, pid in raw_map.items():
        clean_tid = _clean_str(tid, 240)
        clean_pid = _clean_str(pid, 64)
        if clean_tid and clean_pid in seen_ids:
            thread_projects[clean_tid] = clean_pid
    return {"projects": projects, "thread_projects": thread_projects}


def _read_json_file(target) -> dict:
    try:
        raw = json.loads(pathlib.Path(target).read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _load_unlocked(index_path: pathlib.Path, pdir: pathlib.Path) -> dict:
    index_path = pathlib.Path(index_path)
    pdir = pathlib.Path(pdir)
    data = _read_json_file(index_path) if index_path.is_file() else {}
    raw_projects = data.get("projects") if isinstance(data.get("projects"), list) else []
    raw_map = data.get("thread_projects") if isinstance(data.get("thread_projects"), dict) else {}

    projects = []
    seen_ids = set()
    used_slugs = []
    dirty = False

    for idx, item in enumerate(raw_projects):
        if not isinstance(item, dict):
            continue
        pid = _clean_project_id(item.get("id"))
        if not pid or pid in seen_ids:
            continue
        manifest_path = pdir / pid / "project.json"
        record = None
        if manifest_path.is_file():
            manifest = _read_json_file(manifest_path)
            if manifest:
                if not _clean_project_id(manifest.get("id")):
                    manifest["id"] = pid
                record = _normalize_project_record(
                    manifest, idx=idx, strict=False, used_slugs=used_slugs
                )
        if record is None:
            # Legacy v1/v2 index record: lazily migrate to the current schema and seed its manifest.
            record = _normalize_project_record(item, idx=idx, strict=False, used_slugs=used_slugs)
            if record is not None:
                _atomic_write_json(manifest_path, record)
                dirty = True
        if record is None:
            continue
        seen_ids.add(pid)
        used_slugs.append(record.get("slug") or "")
        projects.append(record)

    # Include any manifest on disk that the index does not know about yet.
    try:
        children = sorted(pdir.iterdir()) if pdir.is_dir() else []
    except OSError:
        children = []
    for child in children:
        try:
            if not child.is_dir():
                continue
        except OSError:
            continue
        pid = child.name
        if pid in seen_ids or pid in RESERVED_PROJECT_SLUGS or not _SAFE_PROJECT_ID_RE.match(pid):
            continue
        manifest_path = child / "project.json"
        if not manifest_path.is_file():
            continue
        manifest = _read_json_file(manifest_path)
        if not manifest:
            continue
        claimed_id = _clean_project_id(manifest.get("id"))
        if claimed_id and claimed_id != pid:
            # Skip mismatched manifest directories so a corrupted copy never
            # registers duplicate project ids under two folders.
            continue
        manifest["id"] = pid
        record = _normalize_project_record(
            manifest, idx=len(projects), strict=False, used_slugs=used_slugs
        )
        if record is None:
            continue
        seen_ids.add(pid)
        used_slugs.append(record.get("slug") or "")
        projects.append(record)
        dirty = True

    thread_projects = {}
    for tid, pid in raw_map.items():
        clean_tid = _clean_str(tid, 240)
        clean_pid = _clean_str(pid, 64)
        if clean_tid and clean_pid in seen_ids:
            thread_projects[clean_tid] = clean_pid

    state = {"projects": projects, "thread_projects": thread_projects}
    if dirty:
        _atomic_write_json(index_path, state)
    return state


def _persist(index_path: pathlib.Path, pdir: pathlib.Path, project: dict, state: dict) -> None:
    """Write the project manifest (canonical) and then the index."""
    _atomic_write_json(pathlib.Path(pdir) / project["id"] / "project.json", project)
    _atomic_write_json(index_path, state)


def load_projects_state(path=None, projects_dir=None) -> dict:
    """Return normalized {'projects': [...], 'thread_projects': {...}}."""
    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    with _PROJECTS_LOCK:
        return copy.deepcopy(_load_unlocked(target, pdir))


def cascade_alpha_handle_rename(old_handle, new_handle, *, path=None, projects_dir=None, den_lead_path=None) -> dict:
    """wp-4y0.36: atomically re-point every stored Alpha-handle binding at the new handle.

    Updates each project record's top-level ``lead_alpha_handle`` and every Pack's
    ``lead_alpha_handle`` — in both the canonical manifest (``project.json``) and
    the lightweight index — plus the Den Lead singleton's ``alpha_handle``, whenever
    the stored value matches ``old_handle`` case-insensitively (a leading ``@`` is
    tolerated). ``new_handle`` is normalized strictly BEFORE any disk write, so an
    invalid target can never leave a half-applied cascade. Returns
    ``{"updated_projects": [ids], "updated_packs": [{"project_id", "pack_id"}],
    "updated_den_lead": bool}``.
    """
    old_norm = str(old_handle or "").strip().lower().lstrip("@")
    if not old_norm:
        raise ValueError("old_handle is required")
    new_norm = _normalize_handle(new_handle, strict=True)
    if not new_norm:
        raise ValueError("new_handle is required")
    if new_norm == old_norm:
        return {"updated_projects": [], "updated_packs": [], "updated_den_lead": False}

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    dl_path = _resolve_den_lead_path(den_lead_path=den_lead_path, projects_dir=pdir, index_path=target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        updated_projects: list[str] = []
        updated_packs: list[dict] = []
        state_dirty = False
        for proj in state["projects"]:
            top_changed = False
            pack_hits: list[dict] = []
            if str(proj.get("lead_alpha_handle") or "").strip().lower().lstrip("@") == old_norm:
                proj["lead_alpha_handle"] = new_norm
                top_changed = True
            for pack in proj.get("packs") or []:
                if not isinstance(pack, dict):
                    continue
                pack_hit = False
                # wp-bl9.3: re-point registered domain-Alpha seats and the
                # canonical ``default_alpha`` at the new handle. A seat rename
                # that would collide with another seat in the same Pack keeps
                # the old handle — registered-seat uniqueness is never broken.
                seats = _pack_seats(pack)
                if seats:
                    renamed_old_seat = False
                    for seat in seats:
                        if str(seat.get("handle") or "").strip().lower().lstrip("@") != old_norm:
                            continue
                        other_handles = {
                            str(s.get("handle") or "") for s in seats if s is not seat
                        }
                        if new_norm in other_handles:
                            # Renaming this seat would collide with a sibling —
                            # keep the old handle so seat uniqueness holds.
                            continue
                        seat["handle"] = new_norm
                        renamed_old_seat = True
                    if renamed_old_seat:
                        pack_hit = True
                        if (
                            str(pack.get("default_alpha") or "").strip().lower().lstrip("@")
                            == old_norm
                        ):
                            pack["default_alpha"] = new_norm
                        if (
                            str(pack.get("lead_alpha_handle") or "").strip().lower().lstrip("@")
                            == old_norm
                        ):
                            pack["lead_alpha_handle"] = new_norm
                elif str(pack.get("lead_alpha_handle") or "").strip().lower().lstrip("@") == old_norm:
                    pack["lead_alpha_handle"] = new_norm
                    pack_hit = True
                if pack_hit:
                    pack_hits.append({"project_id": proj.get("id"), "pack_id": pack.get("id")})
            if top_changed or pack_hits:
                proj["updated_at"] = now
                _atomic_write_json(pathlib.Path(pdir) / proj["id"] / "project.json", proj)
                state_dirty = True
            if top_changed:
                updated_projects.append(proj["id"])
            updated_packs.extend(pack_hits)
        if state_dirty:
            _atomic_write_json(target, state)

        updated_den_lead = False
        if dl_path.is_file():
            current = _normalize_den_lead_record(_read_json_file(dl_path), strict=False)
            if str(current.get("alpha_handle") or "").strip().lower().lstrip("@") == old_norm:
                current["alpha_handle"] = new_norm
                current["updated_at"] = now
                _atomic_write_json(dl_path, current)
                updated_den_lead = True

        return {
            "updated_projects": updated_projects,
            "updated_packs": updated_packs,
            "updated_den_lead": updated_den_lead,
        }


def create_project(payload, path=None, projects_dir=None) -> tuple[dict, dict]:
    """Create a new project and return (project, full_state)."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    if not _clean_str(payload.get("name"), 80):
        raise ValueError("Project name is required")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        palette_default = DEFAULT_PROJECT_COLORS[len(state["projects"]) % len(DEFAULT_PROJECT_COLORS)]
        used_ids = {p["id"] for p in state["projects"]}
        pid = "proj_" + uuid.uuid4().hex[:8]
        while pid in used_ids:
            pid = "proj_" + uuid.uuid4().hex[:8]
        record = dict(payload)
        record["id"] = pid
        record["created_at"] = now
        record["updated_at"] = now
        if not record.get("color"):
            record["color"] = palette_default
        used_slugs = [p.get("slug") or "" for p in state["projects"]]
        project = _normalize_project_record(
            record,
            idx=len(state["projects"]),
            strict=True,
            used_slugs=used_slugs,
            palette_default=palette_default,
            auto_detect_presets=True,
        )
        state["projects"].insert(0, project)
        if project.get("lead_thread_id"):
            state["thread_projects"][project["lead_thread_id"]] = pid
        # wp-bl9.3: attribute every registered seat thread to the new Project.
        _map_registered_seat_threads(pid, project.get("packs") or [], state["thread_projects"])
        _persist(target, pdir, project, state)
        return copy.deepcopy(project), copy.deepcopy(state)


def update_project(project_id, payload, path=None, projects_dir=None) -> tuple[dict, dict]:
    """Update fields on an existing project and return (project, full_state)."""
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")

        merged = copy.deepcopy(proj)
        for key, value in payload.items():
            if key in ("id", "version", "created_at", "updated_at", "origin"):
                continue
            merged[key] = value
        # wp-h9q.7: a partial permission_delegation patch that omits gate0_mode must
        # never silently relax a strict_allowlist project back to the default mode.
        _new_delegation = payload.get("permission_delegation")
        if isinstance(_new_delegation, dict) and not str(_new_delegation.get("gate0_mode") or "").strip():
            _cur_g0 = str(((proj.get("permission_delegation") or {}).get("gate0_mode")) or "").strip().lower()
            if _cur_g0 == "strict_allowlist" and isinstance(merged.get("permission_delegation"), dict):
                merged["permission_delegation"]["gate0_mode"] = "strict_allowlist"
        # ``root_cwd`` wins over the legacy ``cwd`` alias when both are supplied.
        if "root_cwd" in payload:
            merged["root_cwd"] = payload.get("root_cwd")
        elif "cwd" in payload:
            merged["root_cwd"] = payload.get("cwd")
        if isinstance(merged.get("root_cwd"), str):
            merged["root_cwd"] = _clean_str(merged.get("root_cwd"), 300)
        merged["id"] = pid
        merged["created_at"] = proj.get("created_at") or now
        merged["updated_at"] = now

        # A ``lead_thread_id`` of ``None`` or blank explicitly clears the seat
        # binding; when the key is omitted the old binding is preserved.
        if "lead_thread_id" in payload and not _clean_str(payload.get("lead_thread_id"), 240):
            merged["lead_thread_id"] = None

        # v3: when a legacy top-level seat field is patched without an explicit
        # ``packs`` payload, keep the primary Pack in step so the Pack record
        # and the mirrors cannot drift apart.
        if "packs" not in payload and any(
            key in payload for key in ("model_stack_id", "lead_alpha_handle", "lead_thread_id")
        ):
            primary = _select_primary_pack(merged.get("packs") or [], merged.get("primary_pack_id"))
            if primary is not None:
                if "model_stack_id" in payload:
                    primary["model_stack_id"] = merged.get("model_stack_id")
                if ("lead_alpha_handle" in payload or "lead_thread_id" in payload) and _pack_seats(primary):
                    # wp-bl9.3: the primary Pack carries registered seats, so a
                    # legacy lead write becomes a default-seat selection — the
                    # mirror fields are derived, never written directly here.
                    _translate_legacy_lead_seat_write(
                        primary,
                        handle=payload.get("lead_alpha_handle", _UNSET),
                        thread=payload.get("lead_thread_id", _UNSET),
                        allow_new_seat=True,
                    )
                else:
                    if "lead_alpha_handle" in payload:
                        primary["lead_alpha_handle"] = merged.get("lead_alpha_handle")
                    if "lead_thread_id" in payload:
                        primary["lead_thread_id"] = merged.get("lead_thread_id")

        # wp-bl9.3 CEO clarification: a whole-``packs`` rewrite is the second
        # surface for smuggling a model-stack switch through nested seat
        # ``model_stack_id`` values. Packs that rewrite a stored Pack keep
        # their registered seat stacks (read-only); unmatched payload Packs
        # are new registrations and keep the add-project-pack semantics.
        if isinstance(payload.get("packs"), list):
            enforced_packs = _enforce_packs_rewrite_seat_stacks(proj, payload["packs"])
            if enforced_packs is not None:
                merged["packs"] = enforced_packs

        # Slug handling: capture the old name/slug BEFORE merging payload so a
        # rename can auto-regenerate a default-derived slug while a custom slug
        # survives renames untouched. An explicit slug edit is normalized here
        # (stripping ``#``, lowercasing, slugifying) and deduped against the
        # other projects below, so ``_normalize_project_record`` never has to
        # raise on a colliding or ``#``-prefixed value.
        old_name = _clean_str(proj.get("name") or "", 80) or pid
        old_slug = str(proj.get("slug") or "").strip().lower()
        old_auto_slug = _slugify(old_name, pid.lower())
        old_slug_was_default = (
            (not old_slug)
            or (old_slug == old_auto_slug)
            or bool(re.match(r"^" + re.escape(old_auto_slug) + r"-\d+$", old_slug))
        )
        new_name = _clean_str(merged.get("name") or "", 80)
        name_changed = bool(new_name) and new_name != old_name

        def _target_slug_base():
            if "slug" in payload:
                norm_payload_slug = _normalize_explicit_slug(payload.get("slug"))
                if norm_payload_slug in RESERVED_PROJECT_SLUGS:
                    raise ValueError(f"Project slug '{norm_payload_slug}' is reserved for Den Lead")
                if not norm_payload_slug:
                    # Caller cleared/blanked the slug -> regenerate from the name.
                    return _slugify(new_name or old_name, pid.lower())
                if norm_payload_slug != old_slug:
                    return norm_payload_slug
                # Unchanged from old slug: still auto-regenerate on rename when
                # the old slug was default-derived.
                if name_changed and old_slug_was_default:
                    return _slugify(new_name, pid.lower())
                return old_slug
            if name_changed and old_slug_was_default:
                return _slugify(new_name, pid.lower())
            return old_slug or _slugify(new_name or old_name, pid.lower())

        used_slugs = [p.get("slug") or "" for p in state["projects"] if p["id"] != pid]
        merged["slug"] = _unique_slug(_target_slug_base(), used_slugs)
        updated = _normalize_project_record(
            merged,
            idx=0,
            strict=True,
            used_slugs=used_slugs,
            palette_default=proj.get("color"),
        )

        for pack in updated.get("packs") or []:
            pack_thread = pack.get("lead_thread_id")
            if pack_thread:
                state["thread_projects"][pack_thread] = pid
        new_thread = updated.get("lead_thread_id")
        if new_thread:
            state["thread_projects"][new_thread] = pid
        # wp-bl9.3: keep every registered seat thread's project attribution.
        _map_registered_seat_threads(pid, updated.get("packs") or [], state["thread_projects"])

        state["projects"][state["projects"].index(proj)] = updated
        _persist(target, pdir, updated, state)
        return copy.deepcopy(updated), copy.deepcopy(state)


def delete_project(project_id, path=None, projects_dir=None) -> tuple[dict, dict]:
    """Delete a project, unassign its threads, and remove its home-dir manifest.

    Manifest-first: the per-project manifest is unlinked before the index is
    rewritten, so a concurrent ``load_projects_state`` can never re-import the
    deleted project from a stale manifest (see wp-4y0.31).
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        idx = next((i for i, p in enumerate(state["projects"]) if p["id"] == pid), None)
        if idx is None:
            raise LookupError(f"Project not found: {pid}")
        removed = state["projects"].pop(idx)
        state["thread_projects"] = {
            tid: mapped for tid, mapped in state["thread_projects"].items() if mapped != pid
        }
        # Manifest-first delete (wp-4y0.31): remove the canonical manifest
        # BEFORE rewriting the index. ``_load_unlocked`` re-imports on-disk
        # manifests the index does not know about, so with the old order a
        # concurrent reader landing between the index write and the manifest
        # unlink re-imported the deleted project (resurrection). With this
        # order the only transient window is the reverse — a manifest that is
        # already gone while the index still lists the project — which can
        # never bring a deleted project back.
        manifest_path = pdir / pid / "project.json"
        try:
            if manifest_path.is_file():
                manifest_path.unlink()
            project_dir = pdir / pid
            if project_dir.is_dir() and not any(project_dir.iterdir()):
                project_dir.rmdir()
        except OSError:
            pass
        _atomic_write_json(target, state)
        return copy.deepcopy(removed), copy.deepcopy(state)


# ---------------------------------------------------------------------------
# Pack CRUD, failover & zero-loss consolidation
# ---------------------------------------------------------------------------

_PACK_EDITABLE_FIELDS = (
    "name",
    "slug",
    "color",
    "model_stack_id",
    "lead_alpha_handle",
    "lead_thread_id",
    # wp-bl9.3: canonical registered-seat edits (lead mirrors are derived).
    "domain_alphas",
    "default_alpha",
    "state",
    "priority",
    "concurrency_cap",
    "label_affinity",
    "legacy_slugs",
)


def add_project_pack(project_id, payload, *, path=None, projects_dir=None) -> tuple[dict, dict, dict]:
    """Add a Pack to an existing project and return (new_pack, project, full_state).

    Adding a second Pack lifts a ``single`` pack policy to ``simultaneous``
    (two or more active Packs) or ``failover`` (otherwise).
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")

        packs = proj.get("packs")
        if not isinstance(packs, list):
            packs = []
            proj["packs"] = packs
        used_pack_ids = {p["id"] for p in packs}
        used_pack_slugs = [p["slug"] for p in packs]

        raw_slug = payload.get("slug")
        if raw_slug is not None and str(raw_slug).strip():
            probe = _normalize_explicit_slug(raw_slug)
            if probe and any(str(p.get("slug") or "").lower() == probe for p in packs):
                raise ValueError(f"Pack slug already exists: {probe}")

        new_pack = _normalize_pack_record(
            payload,
            idx=len(packs),
            strict=True,
            used_pack_ids=used_pack_ids,
            used_pack_slugs=used_pack_slugs,
            fallback_color=proj.get("color"),
        )
        if new_pack is None:
            raise ValueError("pack must be a JSON object")
        packs.append(new_pack)

        policy = proj.get("pack_policy")
        if not isinstance(policy, dict):
            policy = dict(DEFAULT_PACK_POLICY)
            proj["pack_policy"] = policy
        if policy.get("mode") == "single" and len(packs) >= 2:
            active_count = sum(1 for p in packs if p.get("state") == "active")
            policy["mode"] = "simultaneous" if active_count >= 2 else "failover"

        if new_pack.get("lead_thread_id"):
            tid = new_pack["lead_thread_id"]
            state["thread_projects"][tid] = pid
            thread_packs = proj.get("thread_packs")
            if not isinstance(thread_packs, dict):
                thread_packs = {}
            thread_packs[tid] = new_pack["id"]
            proj["thread_packs"] = thread_packs
        # wp-bl9.3: attribute every registered seat thread of the new Pack.
        _map_registered_seat_threads(pid, [new_pack], state["thread_projects"])

        _sync_project_pack_mirrors(proj)
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)
        return copy.deepcopy(new_pack), copy.deepcopy(proj), copy.deepcopy(state)


def update_project_pack(project_id, pack_id, payload, *, path=None, projects_dir=None) -> tuple[dict, dict, dict]:
    """Update one Pack of an existing project and return (pack, project, full_state).

    The Pack ``id`` is immutable; the lookup accepts an exact id, a
    case-insensitive slug, or a legacy slug. ``make_primary: true`` also
    repoints the project's ``primary_pack_id`` at the updated Pack.
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    ref = str(pack_id or "").strip().lstrip("#").strip()
    if not ref:
        raise ValueError("pack_id is required")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        existing = get_project_pack(proj, ref)
        if existing is None:
            raise LookupError(f"Pack not found: {ref}")
        idx = next(i for i, p in enumerate(proj["packs"]) if p["id"] == existing["id"])

        merged = copy.deepcopy(existing)
        for key in _PACK_EDITABLE_FIELDS:
            if key in payload:
                merged[key] = payload[key]
        if "domain_alphas" in payload:
            # wp-bl9.3 CEO clarification: nested seat ``model_stack_id`` is
            # read-only on roster edits — registered seats keep their stack,
            # new seats inherit the Pack stack, and a differing payload value
            # raises here, strictly, before anything is mutated or persisted.
            merged["domain_alphas"] = _enforce_seat_stack_readonly(
                _pack_seats(existing),
                payload.get("domain_alphas"),
                merged.get("model_stack_id"),
            )
        # An explicit ``lead_thread_id`` of ``None``/blank clears the seat
        # binding; omitting the key preserves the old binding.
        if "lead_thread_id" in payload and not _clean_str(payload.get("lead_thread_id"), 240):
            merged["lead_thread_id"] = None
        if ("lead_alpha_handle" in payload or "lead_thread_id" in payload) and _pack_seats(merged):
            # wp-bl9.3: the Pack carries registered seats, so a legacy lead
            # write is folded into the default-seat selection before
            # normalization derives the mirrors. An invalid write raises here,
            # strictly, before anything is persisted.
            _translate_legacy_lead_seat_write(
                merged,
                handle=payload.get("lead_alpha_handle", _UNSET),
                thread=payload.get("lead_thread_id", _UNSET),
                allow_new_seat=True,
            )
        # The Pack id is immutable regardless of what the payload carries.
        merged["id"] = existing["id"]

        others = [p for i, p in enumerate(proj["packs"]) if i != idx]
        used_pack_ids = {p["id"] for p in others}
        used_pack_slugs = [p["slug"] for p in others]
        raw_slug = payload.get("slug")
        if raw_slug is not None and str(raw_slug).strip():
            probe = _normalize_explicit_slug(raw_slug)
            if probe and any(str(p.get("slug") or "").lower() == probe for p in others):
                raise ValueError(f"Pack slug already exists: {probe}")
        updated_pack = _normalize_pack_record(
            merged,
            idx=idx,
            strict=True,
            used_pack_ids=used_pack_ids,
            used_pack_slugs=used_pack_slugs,
            fallback_color=proj.get("color"),
        )
        if updated_pack is None:
            raise ValueError("pack must be a JSON object")
        updated_pack["id"] = existing["id"]
        proj["packs"][idx] = updated_pack

        if _coerce_bool(payload.get("make_primary"), False):
            proj["primary_pack_id"] = updated_pack["id"]

        if updated_pack.get("lead_thread_id"):
            tid = updated_pack["lead_thread_id"]
            state["thread_projects"][tid] = pid
            thread_packs = proj.get("thread_packs")
            if not isinstance(thread_packs, dict):
                thread_packs = {}
            thread_packs[tid] = updated_pack["id"]
            proj["thread_packs"] = thread_packs
        # wp-bl9.3: attribute every registered seat thread of the updated Pack.
        _map_registered_seat_threads(pid, [updated_pack], state["thread_projects"])

        _sync_project_pack_mirrors(proj)
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)
        return copy.deepcopy(updated_pack), copy.deepcopy(proj), copy.deepcopy(state)


def delete_project_pack(
    project_id,
    pack_id,
    *,
    force=False,
    reassign_to_pack_id=None,
    active_running_thread_ids=None,
    path=None,
    projects_dir=None,
) -> tuple[dict, dict, dict]:
    """Delete one Pack of an existing project and return (removed_pack, project, full_state).

    The last Pack of a project can never be deleted (``PackDeleteBlockedError``
    ``code="last_pack"``). Deleting a Pack that still leads active running
    threads is blocked too (``code="pack_has_running_threads"``) unless the
    caller forces the delete or reassigns the threads to another Pack.
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    ref = str(pack_id or "").strip().lstrip("#").strip()
    if not ref:
        raise ValueError("pack_id is required")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        removed_pack = get_project_pack(proj, ref)
        if removed_pack is None:
            raise LookupError(f"Pack not found: {ref}")

        packs = proj.get("packs") or []
        if len(packs) <= 1:
            raise PackDeleteBlockedError("Cannot delete the last pack of a project", code="last_pack")

        thread_packs = proj.get("thread_packs")
        if not isinstance(thread_packs, dict):
            thread_packs = {}
        pack_tids = {tid for tid, mapped in thread_packs.items() if mapped == removed_pack["id"]}
        lead_tid = str(removed_pack.get("lead_thread_id") or "").strip()
        if lead_tid:
            pack_tids.add(lead_tid)
        running = {str(x).strip() for x in (active_running_thread_ids or ()) if str(x or "").strip()}
        running_overlap = sorted(pack_tids & running)
        if running_overlap and not force and not reassign_to_pack_id:
            raise PackDeleteBlockedError(
                f"Pack '{removed_pack['id']}' has {len(running_overlap)} active running thread(s)",
                code="pack_has_running_threads",
                running_thread_ids=running_overlap,
            )

        remaining = [p for p in packs if p["id"] != removed_pack["id"]]
        if reassign_to_pack_id:
            target_pack = get_project_pack({"packs": remaining}, reassign_to_pack_id)
            if target_pack is None:
                raise LookupError(f"Pack not found: {reassign_to_pack_id}")
            for tid in pack_tids:
                if thread_packs.get(tid) == removed_pack["id"]:
                    thread_packs[tid] = target_pack["id"]
        elif force:
            fallback = _select_primary_pack(remaining, proj.get("primary_pack_id"))
            fallback_id = fallback.get("id") if fallback else None
            for tid in pack_tids:
                if fallback_id and thread_packs.get(tid) == removed_pack["id"]:
                    thread_packs[tid] = fallback_id
        else:
            for tid in pack_tids:
                if thread_packs.get(tid) == removed_pack["id"]:
                    thread_packs.pop(tid, None)
        proj["thread_packs"] = thread_packs

        proj["packs"] = remaining
        if proj.get("primary_pack_id") == removed_pack["id"]:
            proj["primary_pack_id"] = None

        _sync_project_pack_mirrors(proj)
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)
        return copy.deepcopy(removed_pack), copy.deepcopy(proj), copy.deepcopy(state)


def _pack_events_path(pdir: pathlib.Path, pid: str) -> pathlib.Path:
    return pathlib.Path(pdir) / pid / "pack-events.jsonl"


def evaluate_project_failover(
    project, *, pack_quotas=None, spend_guard=None, profiles_by_id=None, require_pack_lead=False,
    now=None, last_failover_at=None,
) -> dict:
    """Evaluate whether ``project``'s primary Pack needs to fail over, and to where.

    Reads the project's ``pack_policy`` (mode / ``auto_failover`` / threshold),
    computes a live quota snapshot per Pack via :func:`_resolve_pack_quota`, and
    picks the highest-priority healthy other Pack as the failover candidate.
    Nothing is persisted: this is the read-only evaluation the UI banners, the
    Den cockpit and the auto-failover engine all share.

    ``require_pack_lead=True`` (wp-4y0.41, used by :func:`maybe_auto_failover_project`)
    skips healthy standby Packs that cannot seat a Lead Alpha (no
    ``lead_thread_id`` and no ``lead_alpha_handle``) and reports
    ``standby_pack_has_no_lead`` when a triggered failover has no leaded
    candidate, so auto-resume is never stranded on a null-lead Pack. Manual
    failover (:func:`failover_project_pack`) is unaffected.

    wp-bl9.4 additions:

    - The primary is evaluated even for single-pack / ``single``-mode projects,
      and ``auto_failover_skip_reason`` + ``config_warning`` explain *why*
      auto-failover cannot fire (``single_pack_no_standby``,
      ``policy_mode_single``, ``policy_mode_simultaneous``, ``human_only``,
      ``standby_pack_has_no_lead``, ``cooldown_active``). ``show_banner`` stays
      True when the sole primary hits exhaustion or the threshold.
    - **Emergency standby**: when the primary is hard-exhausted (marked
      ``quota_exhausted``, live-exhausted or a spend-guard breach) and no Pack
      is below the threshold, the highest-priority non-exhausted Pack with
      ``< 98%`` headroom is promoted instead (``emergency_standby=True``),
      still respecting ``require_pack_lead``.
    - **Ping-pong cooldown**: ``last_failover_at`` (ISO string / epoch) within
      ``failover_cooldown_seconds`` (default 300) suppresses the next
      auto-failover — unless the primary is hard-exhausted, which always
      bypasses the cooldown.
    - ``recoverable_pack_ids`` lists the non-primary Packs whose quota has
      recovered (``recovery_eligible``), and the primary's ``exhausted_window``
      / ``exhausted_resets_at`` plus 5h/7d percentages are surfaced for the UI.

    wp-4y0.47: a ``draining``/``quota_exhausted`` Pack becomes an eligible
    standby or a ``recoverable_pack_ids`` candidate only with recorded
    automatic exhaustion evidence (auto ``exhausted_window``, ``quota_exhausted_at``,
    or the ``quota_exhausted`` state itself) and a seated Lead Alpha; a
    manually drained or leadless Pack stays parked until a human re-seats it.
    """
    proj = project if isinstance(project, dict) else {}
    raw_policy = proj.get("pack_policy")
    pack_policy = raw_policy if isinstance(raw_policy, dict) else DEFAULT_PACK_POLICY
    policy_mode = str(pack_policy.get("mode") or DEFAULT_PACK_POLICY["mode"]).strip().lower() or "single"
    auto_failover = bool(pack_policy.get("auto_failover", False))
    threshold_pct = _coerce_int(
        pack_policy.get("failover_quota_pct"), DEFAULT_PACK_POLICY["failover_quota_pct"], 1, 100
    )
    cooldown_seconds = _coerce_int(pack_policy.get("failover_cooldown_seconds"), 300, 0, 86400)

    packs = proj.get("packs") if isinstance(proj.get("packs"), list) else []
    primary = _select_primary_pack(packs, proj.get("primary_pack_id"))
    pack_quota_map = {
        str(p.get("id")): _resolve_pack_quota(
            p,
            pack_quotas=pack_quotas,
            spend_guard=spend_guard,
            profiles_by_id=profiles_by_id,
            threshold_pct=threshold_pct,
            now=now,
        )
        for p in packs
        if isinstance(p, dict) and p.get("id")
    }
    primary_quota = pack_quota_map.get(str(primary.get("id")), {}) if primary else {}

    # wp-bl9.4: the primary is evaluated even when ``len(packs) < 2`` or the
    # policy mode is ``single`` so the diagnostics below can explain why
    # auto-failover cannot fire instead of silently returning an empty verdict.
    triggered = False
    trigger_code = ""
    reason = ""
    spend_guard_breach = False
    if primary is not None:
        primary_platform = primary_quota.get("platform")
        sg = spend_guard if isinstance(spend_guard, dict) else {}
        exhausted_platforms = {str(x or "").strip() for x in (sg.get("exhausted_platforms") or [])}
        spend_guard_breach = bool(
            _coerce_bool(sg.get("limit_reached"), False)
            and (
                primary_platform in exhausted_platforms
                or str(sg.get("active_platform") or "").strip() == primary_platform
            )
        )
        if str(primary.get("state") or "").strip().lower() == "quota_exhausted":
            triggered, trigger_code = True, "pack_state_exhausted"
        elif primary_quota.get("exhausted"):
            triggered, trigger_code = True, "quota_exhausted"
        elif spend_guard_breach:
            triggered, trigger_code = True, "spend_guard_breach"
        elif (
            primary_quota.get("has_quota_cap")
            and primary_quota.get("peak_pct") is not None
            and primary_quota["peak_pct"] >= float(threshold_pct)
        ):
            triggered, trigger_code = True, "quota_threshold"

    # wp-bl9.4: "hard-exhausted" = the primary is fully out (marked
    # quota_exhausted / live-exhausted / spend-guard breach). Hard exhaustion
    # bypasses the cooldown and unlocks the emergency-standby pass.
    is_hard_exhausted = bool(
        primary is not None
        and (
            str(primary.get("state") or "").strip().lower() == "quota_exhausted"
            or primary_quota.get("exhausted")
            or spend_guard_breach
        )
    )

    # wp-bl9.4: ping-pong cooldown guard. A recent auto-failover suppresses the
    # next one while the project hovers near the threshold; an unparseable
    # timestamp fails open (a corrupt log line never blocks failover forever).
    cooldown_active = False
    if last_failover_at is not None and not is_hard_exhausted:
        last_dt = _parse_ts(last_failover_at)
        if last_dt is not None:
            cooldown_active = (
                (_resolve_now_dt(now) - last_dt).total_seconds() < float(cooldown_seconds)
            )

    next_pack = None
    standby_leadless = False
    emergency_standby = False
    if triggered and len(packs) >= 2 and policy_mode != "single":
        ranked = sorted(
            ((idx, p) for idx, p in enumerate(packs) if isinstance(p, dict) and p.get("id")),
            key=lambda entry: (_coerce_int(entry[1].get("priority"), 99, 1, 99), entry[0]),
        )

        def _standby_state_ok(pack):
            # wp-bl9.4: paused Packs stay parked; quota_exhausted/draining
            # Packs are eligible only once their quota has recovered.
            # wp-4y0.47: additionally they must carry recorded *automatic*
            # exhaustion evidence — a manually drained Pack stays parked
            # until a human re-seats it.
            pack_state_entry = str(pack.get("state") or "").strip().lower()
            if pack_state_entry == "paused":
                return False
            if pack_state_entry in ("quota_exhausted", "draining"):
                if not _pack_auto_exhaustion_evidence(pack):
                    return False
                return bool(pack_quota_map.get(str(pack.get("id")), {}).get("recovery_eligible"))
            return True

        def _standby_quota_ok(quota, *, require_healthy):
            if require_healthy:
                return bool(quota.get("healthy"))
            # Emergency pass: any non-exhausted Pack with real headroom < 98%.
            if quota.get("exhausted"):
                return False
            if not quota.get("has_quota_cap"):
                return True
            peak_entry = quota.get("peak_pct")
            return peak_entry is None or float(peak_entry) < 98.0

        for _idx, p in ranked:
            if p.get("id") == primary.get("id"):
                continue
            if not _standby_state_ok(p):
                continue
            if not _standby_quota_ok(pack_quota_map.get(str(p.get("id")), {}), require_healthy=True):
                continue
            if require_pack_lead and not _pack_has_lead(p):
                # wp-4y0.41: auto-failover must not promote a seatless Pack;
                # keep scanning (in priority order) for one that can seat a Lead Alpha.
                standby_leadless = True
                continue
            next_pack = p
            break
        if next_pack is None and is_hard_exhausted:
            # wp-bl9.4: the primary is hard-exhausted and no Pack is below the
            # threshold — rather than stranding the project, promote the
            # highest-priority non-exhausted Pack that still has < 98% headroom.
            for _idx, p in ranked:
                if p.get("id") == primary.get("id"):
                    continue
                if not _standby_state_ok(p):
                    continue
                if not _standby_quota_ok(pack_quota_map.get(str(p.get("id")), {}), require_healthy=False):
                    continue
                if require_pack_lead and not _pack_has_lead(p):
                    standby_leadless = True
                    continue
                next_pack = p
                emergency_standby = True
                break

    if triggered:
        primary_label = primary.get("name") or primary.get("id")
        if trigger_code == "quota_threshold":
            peak = primary_quota.get("peak_pct")
            if peak is not None:
                reason = (
                    f"Primary pack {primary_label} hit {float(peak):.1f}% "
                    f"quota (threshold {threshold_pct}%)"
                )
            else:
                reason = f"Primary pack {primary_label} hit the {threshold_pct}% quota threshold"
        elif trigger_code == "pack_state_exhausted":
            reason = f"Primary pack {primary_label} is marked quota_exhausted"
        elif trigger_code == "spend_guard_breach":
            reason = (
                f"Spend guard limit reached for {primary_quota.get('platform') or 'primary platform'}"
            )
        else:
            reason = f"Primary pack {primary_label} quota exhausted"
        if emergency_standby and next_pack is not None:
            reason = (
                f"{reason} — emergency standby: no Pack is below the {threshold_pct}% threshold, "
                f"promoting {next_pack.get('name') or next_pack.get('id')} for headroom"
            )

    human_only_blocked = (
        str(((proj.get("permission_delegation") or {}).get("mode") or "")).strip().lower() == "human_only"
    )
    should_auto_failover = bool(
        triggered
        and policy_mode == "failover"
        and auto_failover
        and next_pack is not None
        and not human_only_blocked
        and not cooldown_active
    )
    show_banner = bool(
        (triggered and next_pack is not None)
        or (triggered and (len(packs) < 2 or policy_mode == "single"))
        or (triggered and is_hard_exhausted)
    )
    drain_recommended_state = (
        "quota_exhausted"
        if (
            primary_quota.get("exhausted")
            or trigger_code in ("quota_exhausted", "spend_guard_breach", "pack_state_exhausted")
        )
        else "draining"
    )

    # wp-bl9.4: explain *why* auto-failover cannot fire, in priority order.
    auto_failover_skip_reason = ""
    config_warning = ""
    if auto_failover and len(packs) < 2:
        auto_failover_skip_reason = "single_pack_no_standby"
        config_warning = (
            "Auto-failover is enabled, but this project only has 1 pack. "
            "Add a standby pack to enable automatic failover."
        )
    elif auto_failover and policy_mode == "single":
        auto_failover_skip_reason = "policy_mode_single"
        config_warning = (
            "Auto-failover is enabled, but pack policy mode is 'single'. "
            "Switch policy mode to 'failover' to enable automatic failover."
        )
    elif auto_failover and policy_mode == "simultaneous":
        auto_failover_skip_reason = "policy_mode_simultaneous"
    elif triggered and human_only_blocked and auto_failover:
        auto_failover_skip_reason = "human_only"
    elif triggered and next_pack is None and standby_leadless:
        auto_failover_skip_reason = "standby_pack_has_no_lead"
    elif cooldown_active:
        auto_failover_skip_reason = "cooldown_active"

    primary_id_str = str(primary.get("id")) if primary else None
    # wp-4y0.47: a Pack counts as recoverable only when it has recorded
    # automatic exhaustion evidence AND a seated Lead Alpha — the engine must
    # not advertise a manually drained or leadless Pack as a recovery candidate.
    recoverable_pack_ids = [
        str(p.get("id"))
        for p in packs
        if isinstance(p, dict)
        and p.get("id")
        and str(p.get("id")) != primary_id_str
        and _pack_has_lead(p)
        and _pack_auto_exhaustion_evidence(p)
        and pack_quota_map.get(str(p.get("id")), {}).get("recovery_eligible")
    ]

    return {
        "triggered": bool(triggered),
        "trigger_code": trigger_code,
        "reason": reason,
        "policy_mode": policy_mode,
        "auto_failover": auto_failover,
        "threshold_pct": threshold_pct,
        "human_only_blocked": human_only_blocked,
        "should_auto_failover": should_auto_failover,
        "standby_pack_has_no_lead": bool(triggered and next_pack is None and standby_leadless),
        "show_banner": show_banner,
        "primary_pack_id": primary["id"] if primary else None,
        "primary_pack_name": primary.get("name") if primary else None,
        "primary_pack_slug": primary.get("slug") if primary else None,
        "primary_peak_pct": primary_quota.get("peak_pct") if primary else None,
        "primary_five_hour_pct": primary_quota.get("five_hour_pct") if primary else None,
        "primary_seven_day_pct": primary_quota.get("seven_day_pct") if primary else None,
        "primary_five_hour_resets_at": primary_quota.get("five_hour_resets_at") if primary else None,
        "primary_seven_day_resets_at": primary_quota.get("seven_day_resets_at") if primary else None,
        "exhausted_window": primary_quota.get("exhausted_window") if primary else None,
        "exhausted_resets_at": primary_quota.get("exhausted_resets_at") if primary else None,
        "emergency_standby": emergency_standby,
        "cooldown_active": cooldown_active,
        "recoverable_pack_ids": recoverable_pack_ids,
        "auto_failover_skip_reason": auto_failover_skip_reason,
        "config_warning": config_warning,
        "next_pack_id": next_pack["id"] if next_pack else None,
        "next_pack_name": next_pack.get("name") if next_pack else None,
        "next_pack_slug": next_pack.get("slug") if next_pack else None,
        "next_pack_color": next_pack.get("color") if next_pack else None,
        "next_pack_peak_pct": pack_quota_map[next_pack["id"]].get("peak_pct") if next_pack else None,
        "drain_recommended_state": drain_recommended_state,
        "pack_quotas": pack_quota_map,
    }


# ---------------------------------------------------------------------------
# wp-bl9.5: automatic priority failback — promote the highest-priority
# eligible standby Pack when the current primary is healthy but outranked.
# ---------------------------------------------------------------------------

def _failback_recovery_threshold(threshold_pct) -> int:
    """The hysteresis floor (``failover_quota_pct - 15%``) a failback candidate's quota must sit below."""
    return max(1, _coerce_int(threshold_pct, DEFAULT_PACK_POLICY["failover_quota_pct"], 1, 100) - 15)


def _failback_quota_blocker(quota, recovery_threshold) -> str:
    """Why ``quota`` disqualifies a failback candidate, or ``""`` when it passes.

    A candidate needs a FRESH, known reading below the wp-bl9.4 recovery
    hysteresis floor: a stale (``quota_live`` False) or absent reading is
    refused, and so is one at/above ``threshold - 15%`` (promoting a Pack that
    is about to trip the trigger again would only ping-pong). Uncapped
    runtimes (local GPU / pay-as-you-go) carry no cap to recover past and
    always pass, mirroring :func:`_resolve_pack_quota`.
    """
    if not isinstance(quota, dict):
        return "quota_unknown"
    if not quota.get("has_quota_cap"):
        return ""
    if quota.get("exhausted") or quota.get("live_exhausted"):
        return "quota_exhausted"
    if not quota.get("quota_live"):
        return "quota_stale"
    peak = quota.get("peak_pct")
    if peak is None:
        return "quota_unknown"
    if float(peak) >= float(recovery_threshold):
        return "quota_above_recovery_floor"
    return ""


def _failback_candidate_blocker(pack, quota, *, recovery_threshold, require_pack_lead=True) -> str:
    """Why ``pack`` cannot be auto-promoted by the failback engine, or ``""`` when eligible.

    Composes the wp-4y0.47 / wp-bl9.4 lifecycle guards: a paused Pack is a
    human decision; a ``quota_exhausted``/``draining`` Pack needs recorded
    *automatic* exhaustion evidence AND a recovered live quota (the recovery
    sweep normally moves it to ``standby`` first — this stays correct when the
    sweep has not run); a seatless Pack can never be auto-promoted; then the
    fresh-quota floor from :func:`_failback_quota_blocker`.
    """
    state = str(pack.get("state") or "").strip().lower()
    if state == "paused":
        return "pack_paused"
    if state in ("quota_exhausted", "draining"):
        if not _pack_auto_exhaustion_evidence(pack):
            return "manual_drain_parked"
        if not (quota if isinstance(quota, dict) else {}).get("recovery_eligible"):
            return "quota_not_recovered"
    if require_pack_lead and not _pack_has_lead(pack):
        return "leadless"
    return _failback_quota_blocker(quota, recovery_threshold)


def _authoritative_pack_attribution(proj, thread_id, sessions=None):
    """Authoritative project Pack attribution for a session thread (wp-bl9.5 fix).

    ALL attribution goes through the :mod:`seat_authority` resolver, which
    weighs every explicit channel — the ``thread_packs`` mirror, domain seats,
    lead mirrors and roster bindings (the actual running/queued Beta/Pup Pack
    bindings) — against the thread AND its verified rotation leaf. The caller
    must never read the mirror directly: a stale mirror entry pointing at
    Pack A must not short-circuit the resolver's conflict arbitration when
    the authoritative roster/seat says B.

    Returns ``(state, pack_id)``:

    * ``("resolved", "<pack id>")`` — the explicit channels agree on one Pack;
    * ``("conflict", "")`` — the channels dispute: no Pack may be guessed;
      the caller pins conservatively;
    * ``("unknown", "")`` — the resolver raised, returned malformed evidence
      or is unavailable (lazy import), or saw no explicit claim at all: the
      caller falls back to conservative plausibility (the queried Pack's own
      bindings and the same-project declaration), never exclusive
      attribution.

    The session's provider-profile ``pack_id`` is never consulted: two Packs
    can share profile ``"codex"``, so a profile value is NOT a project Pack
    identifier and carries no authority.
    """
    tid = str(thread_id or "").strip()
    if not tid:
        return ("unknown", "")
    try:
        import seat_authority
        res = seat_authority.attribute_thread_to_pack(proj, tid, sessions=sessions)
        if not isinstance(res, dict):
            return ("unknown", "")
        if res.get("conflict"):
            return ("conflict", "")
        attributed = str(res.get("pack_id") or "").strip()
        return ("resolved", attributed) if attributed else ("unknown", "")
    except Exception:  # noqa: BLE001 - corrupt/failed evidence: stay conservative
        return ("unknown", "")


def _thread_equals(a, b) -> bool:
    """Prefix-alias-aware thread equality mirroring the resolver's own
    matching (``harness:x`` == ``x``); plain equality when the resolver
    helper is unavailable. Best-effort: never raises."""
    a = str(a or "").strip()
    b = str(b or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    try:
        import seat_authority
        fn = getattr(seat_authority, "_same_thread", None)
        if callable(fn):
            return bool(fn(a, b))
    except Exception:  # noqa: BLE001 - aliasing is best-effort
        pass
    return False


def _pack_plausibly_binds(pack_rec, tp_map, pack_thread_ids, thread_id) -> bool:
    """True when the queried Pack's OWN explicit bindings name the thread:
    a ``thread_packs`` mirror entry, a roster ``thread_ids`` member, the lead
    mirror or a domain seat (alias-aware).

    Conservative plausibility signal for BOTH arbitration buckets: when the
    resolver found contested claims, or FAILED (resolver failure/malformed/
    unavailable), the queried Pack stays conservatively pinned if it
    plausibly binds this thread (over-pinning is the safe direction — a
    failure must not under-pin a Pack that plausibly owns the thread). It is
    never exclusive attribution: a plausibility binding pins the queried
    Pack only, and the resolver remains the sole attribution channel."""
    tid = str(thread_id or "").strip()
    pack_rec = pack_rec if isinstance(pack_rec, dict) else {}
    pid = str(pack_rec.get("id") or "").strip()
    if not tid or not pid:
        return False
    if str(tp_map.get(tid) or "").strip() == pid:
        return True
    if any(_thread_equals(tid, m) for m in pack_thread_ids):
        return True
    if _thread_equals(tid, pack_rec.get("lead_thread_id")):
        return True
    seats = pack_rec.get("domain_alphas")
    if isinstance(seats, list):
        for seat in seats:
            if isinstance(seat, dict) and _thread_equals(tid, seat.get("thread_id")):
                return True
    return False


def _active_pack_session_threads(proj, pack_id, sessions):
    """Sessions actively running on Pack ``pack_id`` (the wp-bl9.5 busy guard).

    Attribution (wp-bl9.5 fix + reviewer blocker):
    :func:`_authoritative_pack_attribution` arbitrates ALL explicit channels —
    mirror, domain seats, lead mirrors, rosters — against the thread and its
    verified rotation leaf. The ``thread_packs`` mirror is never an
    attribution channel here: a stale mirror entry pointing at Pack A must
    not short-circuit arbitration when the authoritative roster/seat says B
    (that under-pinned a contested running worker); on resolver failure it
    remains only a conservative plausibility signal, never exclusive
    attribution.

    * ``resolved`` — the session pins ONLY the attributed Pack (a mismatch
      skips: the precise binding beats every fallback);
    * ``conflict`` — no Pack may be guessed; the queried Pack stays
      conservatively pinned when it plausibly binds the thread
      (:func:`_pack_plausibly_binds`) or the session declares this project.
      Over-pinning is the safe direction; the busy guard and the caller's
      lock/cooldown are preserved;
    * ``unknown`` (resolver failure/malformed/unavailable, or no explicit
      claim) — conservative plausibility, never exclusive attribution: the
      queried Pack stays pinned when the thread plausibly binds it
      (:func:`_pack_plausibly_binds` — mirror entry, roster, lead mirror or
      domain seat, alias-aware) or the session declares this project, so a
      resolver failure cannot under-pin a Pack that plausibly owns the
      thread. The mirror alone never attributes a session on failure. For
      truly unbound old fixtures with no project declaration the legacy
      profile-value compatibility pin stands. The provider-profile
      ``pack_id`` is NOT a project Pack identifier: it infers no authority,
      and an explicitly FOREIGN project session can never pin through a
      profile collision.

    Archived and rotated-away sessions are excluded, and only
    :data:`_ACTIVE_SESSION_STATUSES` count as busy — an ``error`` thread is
    not an in-flight turn and must not pin the project forever.
    """
    proj = proj if isinstance(proj, dict) else {}
    pack_id = str(pack_id or "").strip()
    if not pack_id:
        return []
    pid = str(proj.get("id") or "")
    tp_map = proj.get("thread_packs") if isinstance(proj.get("thread_packs"), dict) else {}
    pack_rec = None
    pack_thread_ids = set()
    for p in proj.get("packs") or []:
        if isinstance(p, dict) and str(p.get("id") or "") == pack_id:
            pack_rec = p
            pack_thread_ids = {str(t) for t in (p.get("thread_ids") or []) if t}
            break
    out: list = []
    for s in sessions or []:
        if not isinstance(s, dict):
            continue
        tid = str(s.get("id") or "").strip()
        if not tid:
            continue
        if s.get("archived") or str(s.get("rotated_to") or "").strip():
            continue
        status = str(s.get("status") or "").strip().lower()
        if status not in _ACTIVE_SESSION_STATUSES:
            continue
        declared = str(s.get("project_id") or "").strip()
        state, attributed = _authoritative_pack_attribution(proj, tid, sessions)
        if state == "resolved":
            if attributed != pack_id:
                continue
        elif state == "conflict":
            # Contested explicit claims: no Pack may be guessed. Conservatively
            # pin when the queried Pack plausibly binds this thread or the
            # session declares this project.
            if not (declared == pid
                    or _pack_plausibly_binds(pack_rec, tp_map, pack_thread_ids, tid)):
                continue
        else:
            # unknown: resolver failure/malformed/unavailable, or no explicit
            # claim at all. Conservative plausibility, never exclusive
            # attribution: the queried Pack that plausibly binds this thread
            # (mirror / roster / lead / seat) stays pinned so a resolver
            # failure cannot under-pin it.
            if declared == pid or _pack_plausibly_binds(pack_rec, tp_map, pack_thread_ids, tid):
                pass  # same-project declaration / plausible binding of this Pack
            elif declared:
                continue  # an explicitly foreign project never pins via profile collision
            elif str(s.get("pack_id") or "").strip() != pack_id:
                continue  # no compatibility hook for this Pack
            # else: truly unbound legacy fixture — the profile-value
            # compatibility pin below. Compatibility, NOT authority: the
            # provider-profile pack_id is not a project Pack identifier.
        out.append(s)
    return out


def evaluate_project_failback(
    project, *, pack_quotas=None, spend_guard=None, profiles_by_id=None, require_pack_lead=True,
    now=None, last_failover_at=None, last_failover_trigger="", sessions=None,
) -> dict:
    """Evaluate whether ``project`` should automatically FAIL BACK to a higher-priority Pack.

    wp-bl9.5 is the mirror image of :func:`evaluate_project_failover`: that
    engine fires when the primary is over quota; this one fires when the
    primary is HEALTHY but a higher-priority Pack has recovered fresh quota
    (e.g. after a subscription upgrade) and is sitting in ``standby``.
    Nothing is persisted: this is the read-only evaluation the engine, the
    sweeps and the UI banners share.

    Strict opt-in and guards, in order:

    - ``pack_policy.mode == "failover"`` and ``auto_failover is True``;
      ``human_only`` delegation, paused/archived projects, single-Pack
      projects and a triggered/exhausted primary all refuse.
    - **Manual-switch lock**: a most-recent ``pack_failover`` audit event with
      a non-engine ``trigger`` (``"manual"`` by default) is an intentional
      human switch — failback never silently overrides it. Any engine event
      (``auto_failover`` / ``auto_failback``) after it clears the lock.
    - **Ping-pong cooldown**: unlike hard exhaustion, failback never bypasses
      ``failover_cooldown_seconds`` — it is always optional.
    - **Busy-thread deferral**: when ``sessions`` is a list, in-flight turns
      attributed to the current primary Pack defer the switch (the caller
      retries on the next background sweep). ``sessions=None`` leaves the
      guard inactive (no live session tracking available).
    - **Candidate**: the highest-priority (lowest ``priority`` number) Pack
      strictly above the primary that passes :func:`_failback_candidate_blocker`
      — configured/live lead (never leadless), not paused/manually drained,
      and a fresh quota reading below the ``threshold - 15%`` recovery floor.

    ``skip_reason`` explains every refusal (``policy_mode_single``,
    ``auto_failover_disabled``, ``human_only``, ``project_paused``,
    ``primary_not_healthy``, ``manual_switch_locked``, ``cooldown_active``,
    ``threads_busy``, ``standby_pack_has_no_lead``,
    ``no_eligible_higher_priority_pack``); ``candidate_blockers`` lists the
    per-Pack reason for a refused higher-priority Pack.
    """
    proj = project if isinstance(project, dict) else {}
    raw_policy = proj.get("pack_policy")
    pack_policy = raw_policy if isinstance(raw_policy, dict) else DEFAULT_PACK_POLICY
    policy_mode = str(pack_policy.get("mode") or DEFAULT_PACK_POLICY["mode"]).strip().lower() or "single"
    auto_failover = bool(pack_policy.get("auto_failover", False))
    threshold_pct = _coerce_int(
        pack_policy.get("failover_quota_pct"), DEFAULT_PACK_POLICY["failover_quota_pct"], 1, 100
    )
    cooldown_seconds = _coerce_int(pack_policy.get("failover_cooldown_seconds"), 300, 0, 86400)
    recovery_threshold = _failback_recovery_threshold(threshold_pct)

    packs = proj.get("packs") if isinstance(proj.get("packs"), list) else []
    primary = _select_primary_pack(packs, proj.get("primary_pack_id"))
    primary_id = str(primary.get("id")) if primary else None
    pack_quota_map = {
        str(p.get("id")): _resolve_pack_quota(
            p,
            pack_quotas=pack_quotas,
            spend_guard=spend_guard,
            profiles_by_id=profiles_by_id,
            threshold_pct=threshold_pct,
            now=now,
        )
        for p in packs
        if isinstance(p, dict) and p.get("id")
    }
    primary_quota = pack_quota_map.get(primary_id or "", {}) if primary else {}

    human_only_blocked = (
        str(((proj.get("permission_delegation") or {}).get("mode") or "")).strip().lower() == "human_only"
    )
    proj_status = str(proj.get("status") or "").strip().lower()

    cooldown_active = False
    if last_failover_at is not None:
        last_dt = _parse_ts(last_failover_at)
        if last_dt is not None:
            cooldown_active = (_resolve_now_dt(now) - last_dt).total_seconds() < float(cooldown_seconds)
    manual_switch_locked = bool(
        str(last_failover_trigger or "").strip().lower()
        and str(last_failover_trigger).strip().lower() not in AUTO_FAILOVER_TRIGGERS
    )

    busy_threads: list = []
    if isinstance(sessions, list) and primary_id:
        busy_threads = _active_pack_session_threads(proj, primary_id, sessions)

    # Candidate scan: highest-priority Pack strictly above the primary that
    # passes every guard. Refusals are collected per Pack for diagnostics.
    candidate = None
    candidate_blockers: list = []
    primary_priority = (
        _coerce_int(primary.get("priority"), 99, 1, 99) if primary else 99
    )
    if primary is not None:
        ranked = sorted(
            ((idx, p) for idx, p in enumerate(packs) if isinstance(p, dict) and p.get("id")),
            key=lambda entry: (_coerce_int(entry[1].get("priority"), 99, 1, 99), entry[0]),
        )
        for _idx, p in ranked:
            if p.get("id") == primary_id:
                continue
            prio = _coerce_int(p.get("priority"), 99, 1, 99)
            if prio >= primary_priority:
                # Not outranking the primary: priority order already prefers
                # the current Pack, so it is not a failback candidate at all.
                continue
            blocker = _failback_candidate_blocker(
                p,
                pack_quota_map.get(str(p.get("id")), {}),
                recovery_threshold=recovery_threshold,
                require_pack_lead=require_pack_lead,
            )
            if blocker:
                candidate_blockers.append({"pack_id": str(p.get("id")), "blocker": blocker})
                continue
            candidate = p
            break

    skip_reason = ""
    if len(packs) < 2:
        skip_reason = "single_pack_no_standby"
    elif policy_mode != "failover":
        skip_reason = "policy_mode_simultaneous" if policy_mode == "simultaneous" else "policy_mode_single"
    elif not auto_failover:
        skip_reason = "auto_failover_disabled"
    elif human_only_blocked:
        skip_reason = "human_only"
    elif proj_status in ("paused", "archived"):
        skip_reason = "project_%s" % proj_status
    elif primary is None:
        skip_reason = "no_primary_pack"
    elif (
        str(primary.get("state") or "").strip().lower() == "quota_exhausted"
        or primary_quota.get("exhausted")
        or primary_quota.get("threshold_hit")
    ):
        # The primary is in trouble: that is the failover path's job, never a
        # silent "back to priority order" promotion.
        skip_reason = "primary_not_healthy"
    elif manual_switch_locked:
        skip_reason = "manual_switch_locked"
    elif cooldown_active:
        skip_reason = "cooldown_active"
    elif busy_threads:
        skip_reason = "threads_busy"
    elif candidate is None and candidate_blockers and all(
        b.get("blocker") == "leadless" for b in candidate_blockers
    ):
        skip_reason = "standby_pack_has_no_lead"
    elif candidate is None:
        skip_reason = "no_eligible_higher_priority_pack"

    eligible = not skip_reason
    reason = ""
    if eligible:
        cand_label = candidate.get("name") or candidate.get("slug") or candidate.get("id")
        prim_label = primary.get("name") or primary.get("slug") or primary.get("id")
        cand_peak = pack_quota_map.get(str(candidate.get("id")), {}).get("peak_pct")
        reason = (
            "Priority failback: %s (priority %d) outranks primary %s (priority %d) "
            "with fresh quota %s (< %d%% recovery floor)"
            % (
                cand_label,
                _coerce_int(candidate.get("priority"), 99, 1, 99),
                prim_label,
                primary_priority,
                ("%.1f%%" % float(cand_peak)) if cand_peak is not None else "no cap",
                recovery_threshold,
            )
        )

    return {
        "eligible": eligible,
        "skip_reason": skip_reason,
        "reason": reason,
        "policy_mode": policy_mode,
        "auto_failover": auto_failover,
        "threshold_pct": threshold_pct,
        "recovery_threshold_pct": recovery_threshold,
        "cooldown_seconds": cooldown_seconds,
        "cooldown_active": cooldown_active,
        "manual_switch_locked": manual_switch_locked,
        "human_only_blocked": human_only_blocked,
        "project_status": proj_status,
        "threads_busy": bool(busy_threads),
        "busy_thread_ids": [str(s.get("id") or "") for s in busy_threads if isinstance(s, dict)],
        "primary_pack_id": primary_id,
        "primary_priority": primary_priority if primary is not None else None,
        "candidate_pack_id": candidate.get("id") if candidate else None,
        "candidate_pack_name": candidate.get("name") if candidate else None,
        "candidate_pack_slug": candidate.get("slug") if candidate else None,
        "candidate_priority": (
            _coerce_int(candidate.get("priority"), 99, 1, 99) if candidate else None
        ),
        "candidate_peak_pct": (
            pack_quota_map.get(str(candidate.get("id")), {}).get("peak_pct") if candidate else None
        ),
        "candidate_blockers": candidate_blockers,
        "pack_quotas": pack_quota_map,
    }


def failover_project_pack(
    project_id,
    target_pack_id,
    *,
    reason="",
    drain_current_state="draining",
    actor="",
    trigger="manual",
    quota_pct=None,
    threshold_pct=None,
    lead_wake_status=None,
    exhausted_window=None,
    exhausted_resets_at=None,
    emergency_standby=None,
    path=None,
    projects_dir=None,
) -> tuple[dict, dict, dict]:
    """Fail a project over to ``target_pack_id`` and return (event, project, full_state).

    The target Pack becomes ``active`` and the project's primary; every other
    active Pack (and the previous primary) moves to ``drain_current_state``
    unless it is already ``paused``/``quota_exhausted``. Each failover appends
    one audit event to ``<pdir>/<pid>/pack-events.jsonl``.

    ``trigger`` records what caused the failover (``"manual"`` by default,
    ``"auto_failover"`` from :func:`maybe_auto_failover_project`, or wp-bl9.5's
    ``"auto_failback"`` from :func:`maybe_auto_failback_project`); ``quota_pct``,
    ``threshold_pct`` and ``lead_wake_status`` are recorded alongside it when given.
    Both engine triggers count as engine provenance: an automatic promotion may
    never target a leadless Pack, and the drains the engine writes stay
    auto-recoverable while a human re-drain stays parked.

    wp-bl9.4 additions: when the drained Pack ends up ``quota_exhausted``,
    ``exhausted_window`` (the quota window that drained it) and
    ``exhausted_resets_at`` (when its quota resets) are persisted on that Pack
    so a later tick can decide recovery; the promoted Pack's stale exhaustion
    markers are cleared; and all three of ``exhausted_window``,
    ``exhausted_resets_at`` and ``emergency_standby`` land on the audit event
    when provided.

    wp-4y0.47 review fix: when the auto-failover engine (``trigger=
    "auto_failover"``) drains the previous primary to ``draining`` on a
    quota-threshold trigger (peaked but not exhausted, so no window marker),
    the Pack is stamped with ``quota_exhausted_at`` — the same evidence
    :func:`_pack_auto_exhaustion_evidence` accepts — so a healed threshold
    drain still auto-recovers while a human-set drain stays parked.
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    ref = str(target_pack_id or "").strip().lstrip("#").strip()
    if not ref:
        raise ValueError("target_pack_id is required")
    drain_state = str(drain_current_state or "draining").strip().lower()
    if drain_state not in ("draining", "standby", "paused", "quota_exhausted"):
        raise ValueError(
            f"Invalid drain_current_state '{drain_current_state}'; "
            "expected one of ('draining', 'standby', 'paused', 'quota_exhausted')"
        )

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        target_pack = get_project_pack(proj, ref)
        if target_pack is None:
            raise LookupError(f"Pack not found: {ref}")
        if str(trigger or "manual").strip().lower() in AUTO_FAILOVER_TRIGGERS and not _pack_has_lead(target_pack):
            # wp-4y0.47: defense in depth behind require_pack_lead in
            # evaluate_project_failover — an automatic failover may never
            # promote a leadless Pack. Explicit manual targets stay allowed.
            # wp-bl9.5: the priority-failback trigger is held to the same rule.
            raise ValueError(
                f"Auto-failover target pack '{ref}' has no lead; "
                "assign a Lead Alpha or fail over manually"
            )

        from_pack_id = proj.get("primary_pack_id")
        # wp-bl9.4: cleaned exhaustion markers for the drained Pack.
        window_clean = _clean_str(exhausted_window or "", 40).strip().lower() or None
        resets_clean = _clean_str(exhausted_resets_at or "", 80).strip() or None
        # wp-4y0.47 review fix: drain provenance. Only the auto-failover engine
        # (trigger="auto_failover" / wp-bl9.5 "auto_failback") marks the drains
        # it writes; a human/manual drain carries no marker and stays parked
        # until a human re-seats it.
        engine_drain = str(trigger or "manual").strip().lower() in AUTO_FAILOVER_TRIGGERS
        for p in proj["packs"]:
            if p["id"] == target_pack["id"]:
                p["state"] = "active"
                # wp-bl9.4: the promoted Pack must not carry the previous
                # primary's stale exhaustion markers.
                p.pop("exhausted_window", None)
                p.pop("exhausted_resets_at", None)
                # wp-4y0.47: same for the auto-exhaustion stamp.
                p.pop("quota_exhausted_at", None)
            elif p.get("state") == "active" or p["id"] == from_pack_id:
                if p.get("state") not in ("paused", "quota_exhausted") or p["id"] == from_pack_id:
                    p["state"] = drain_state
                    if not engine_drain:
                        # A human re-drain must not inherit engine provenance.
                        p.pop("quota_exhausted_at", None)
                    if drain_state == "quota_exhausted" and p["id"] == from_pack_id:
                        # wp-bl9.4: remember WHICH window drained the Pack and
                        # when its quota resets, so a later tick can recover it.
                        if window_clean is not None:
                            p["exhausted_window"] = window_clean
                        if resets_clean is not None:
                            p["exhausted_resets_at"] = resets_clean
                    elif (
                        drain_state == "draining"
                        and p["id"] == from_pack_id
                        and engine_drain
                    ):
                        # wp-4y0.47 review fix: the engine's most common drain
                        # is the quota_threshold trigger — the Pack peaked at
                        # the threshold but is NOT exhausted, so no window
                        # marker is written. Without provenance the drained
                        # Pack was indistinguishable from a human drain and
                        # :func:`recover_exhausted_packs` never returned it to
                        # standby once its quota healed. Stamp the drain with
                        # the auto-exhaustion evidence timestamp so the
                        # recovery sweep can tell engine-set from human-set.
                        p["quota_exhausted_at"] = now
        proj["primary_pack_id"] = target_pack["id"]

        _sync_project_pack_mirrors(proj)
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)

        event = {
            "id": "evt_" + uuid.uuid4().hex[:8],
            "event": "pack_failover",
            "project_id": pid,
            "from_pack_id": from_pack_id,
            "to_pack_id": target_pack["id"],
            "to_pack_slug": target_pack.get("slug"),
            "to_lead_alpha_handle": target_pack.get("lead_alpha_handle"),
            "to_lead_thread_id": target_pack.get("lead_thread_id"),
            "drain_current_state": drain_state,
            "reason": _clean_str(reason, 400),
            "actor": _clean_str(actor, 120),
            "trigger": _clean_str(trigger, 64) or "manual",
            "timestamp": now,
        }
        for extra_key, extra_val in (
            ("quota_pct", quota_pct),
            ("threshold_pct", threshold_pct),
            ("lead_wake_status", lead_wake_status),
            ("exhausted_window", window_clean),
            ("exhausted_resets_at", resets_clean),
            ("emergency_standby", emergency_standby),
        ):
            if extra_val is not None:
                event[extra_key] = extra_val
        log_path = _pack_events_path(pdir, pid)
        # Generic JSONL reader shared with the fence-event log.
        previous = _read_fence_events_unlocked(log_path)
        _atomic_write_jsonl(log_path, previous + [event])
        return copy.deepcopy(event), copy.deepcopy(proj), copy.deepcopy(state)


def append_pack_event(project_id, fields, *, path=None, projects_dir=None) -> dict:
    """Append one audit event to a project's ``pack-events.jsonl`; returns the event.

    Mirrors the audit trail :func:`failover_project_pack` writes. Callers pass
    the event payload (``event``, ``reason``, ...); ``id``, ``timestamp`` and
    ``project_id`` are filled in. Used by the approved stack cutover
    (wp-bl9.3) to record per-seat handoff results durably.
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    if not isinstance(fields, dict):
        raise ValueError("fields must be a JSON object")
    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    event = {"id": "evt_" + uuid.uuid4().hex[:8], "timestamp": _now_iso(), "project_id": pid}
    for key, val in fields.items():
        event[key] = copy.deepcopy(val)
    with _PROJECTS_LOCK:
        log_path = _pack_events_path(pdir, pid)
        # Generic JSONL reader shared with the fence-event log.
        previous = _read_fence_events_unlocked(log_path)
        _atomic_write_jsonl(log_path, previous + [event])
    return copy.deepcopy(event)


def _latest_pack_failover_provenance(pdir, pid):
    """``(timestamp, trigger)`` of the most recent ``pack_failover`` event, or ``(None, "")``.

    wp-bl9.5: the trigger separates engine writes (``auto_failover`` /
    ``auto_failback``) from human ones (``manual`` is the API default). A
    most-recent human write is an intentional switch that automatic priority
    failback must not silently override; any later engine event clears it.
    Used by :func:`evaluate_project_failback`. An absent or unreadable log
    fails open (``(None, "")`` → no lock, no cooldown).
    """
    log_path = _pack_events_path(pdir, pid)
    events = _read_fence_events_unlocked(log_path)
    latest_raw = None
    latest_trigger = ""
    latest_dt = None
    for event in events:
        if not isinstance(event, dict) or event.get("event") != "pack_failover":
            continue
        raw = event.get("timestamp")
        event_dt = _parse_ts(raw)
        if event_dt is None:
            continue
        if latest_dt is None or event_dt > latest_dt:
            latest_dt = event_dt
            latest_raw = raw
            latest_trigger = str(event.get("trigger") or "").strip().lower()
    return latest_raw, latest_trigger


def _latest_pack_failover_at(pdir, pid):
    """Raw timestamp of the most recent ``pack_failover`` audit event, or ``None``.

    Used by :func:`maybe_auto_failover_project` for the wp-bl9.4 ping-pong
    cooldown: the engine reads its own history from the durable event log so
    the cooldown survives restarts. An absent or unreadable log fails open
    (``None`` → no cooldown).
    """
    return _latest_pack_failover_provenance(pdir, pid)[0]


def recover_exhausted_packs(
    project_id, *, pack_quotas=None, spend_guard=None, profiles_by_id=None, now=None,
    path=None, projects_dir=None,
) -> tuple[list[dict], dict, dict]:
    """Move non-primary Packs whose quota healed back to ``standby``.

    wp-bl9.4: a Pack drained to ``quota_exhausted`` stayed parked forever once
    its quota recovered, because the standby search skips that state. This
    sweep runs at the top of :func:`maybe_auto_failover_project`: every
    non-primary Pack in ``quota_exhausted``/``draining`` is re-evaluated via
    :func:`_resolve_pack_quota` and, when ``recovery_eligible`` (live quota
    data, nothing still exhausted, and peak below the recovery threshold — or
    the recorded reset time has passed), it moves back to ``standby``, its
    stale exhaustion markers are popped, and one ``pack_quota_recovered``
    audit event is appended per Pack.

    wp-4y0.47 lifecycle contract: the sweep only touches Packs with recorded
    *automatic* exhaustion evidence (:func:`_pack_auto_exhaustion_evidence`)
    that can seat a Lead Alpha (:func:`_pack_has_lead`). A manually drained
    Pack (``draining`` without markers), a leadless Pack, and every Pack of a
    paused/archived project stay exactly as they are — re-seating those is a
    human decision, never an automatic one.

    Returns ``(events, project, full_state)``; ``events`` is empty and nothing
    is written when no Pack is recoverable.
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    events: list = []
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p.get("id") == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {project_id}")
        # wp-4y0.47: a paused/archived project's Packs are a human decision —
        # the automatic recovery sweep never touches them.
        proj_status = str(proj.get("status") or "").strip().lower()
        if proj_status in ("paused", "archived"):
            return [], copy.deepcopy(proj), copy.deepcopy(state)
        raw_policy = proj.get("pack_policy")
        pack_policy = raw_policy if isinstance(raw_policy, dict) else DEFAULT_PACK_POLICY
        threshold_pct = _coerce_int(
            pack_policy.get("failover_quota_pct"), DEFAULT_PACK_POLICY["failover_quota_pct"], 1, 100
        )
        packs = proj.get("packs") if isinstance(proj.get("packs"), list) else []
        primary = _select_primary_pack(packs, proj.get("primary_pack_id"))
        primary_id = primary.get("id") if primary else None
        now_iso = _now_iso()
        for p in packs:
            if not isinstance(p, dict) or not p.get("id"):
                continue
            if primary_id is not None and p["id"] == primary_id:
                # The primary is never recovered here: if it is exhausted the
                # engine fails the project over instead of silently re-seating it.
                continue
            pack_state_entry = str(p.get("state") or "").strip().lower()
            if pack_state_entry not in ("quota_exhausted", "draining"):
                continue
            if not _pack_has_lead(p):
                # wp-4y0.47: a leadless Pack cannot seat a Lead Alpha even after
                # recovery; leaving it parked keeps the engine from re-seating a
                # null-lead Pack through the recover -> promote chain that
                # stranded project my-app on 2026-12-23.
                continue
            if not _pack_auto_exhaustion_evidence(p):
                # wp-4y0.47: no recorded automatic exhaustion (a manual drain or
                # unknown provenance) — stay parked until a human re-seats it.
                continue
            quota = _resolve_pack_quota(
                p,
                pack_quotas=pack_quotas,
                spend_guard=spend_guard,
                profiles_by_id=profiles_by_id,
                threshold_pct=threshold_pct,
                now=now,
            )
            if not quota.get("recovery_eligible"):
                continue
            previous_state = pack_state_entry
            previous_window = _clean_str(p.get("exhausted_window") or "", 40) or None
            p["state"] = "standby"
            p.pop("exhausted_window", None)
            p.pop("exhausted_resets_at", None)
            # wp-4y0.47: clear the stale auto-exhaustion stamp too, so a LATER
            # manual drain of this Pack never inherits old evidence.
            p.pop("quota_exhausted_at", None)
            events.append({
                "id": "evt_" + uuid.uuid4().hex[:8],
                "event": "pack_quota_recovered",
                "project_id": pid,
                "pack_id": p["id"],
                "pack_slug": p.get("slug"),
                "previous_state": previous_state,
                "new_state": "standby",
                "previous_exhausted_window": previous_window,
                "peak_pct": quota.get("peak_pct"),
                "five_hour_pct": quota.get("five_hour_pct"),
                "seven_day_pct": quota.get("seven_day_pct"),
                "threshold_pct": threshold_pct,
                "recovery_threshold_pct": max(1, threshold_pct - 15),
                "timestamp": now_iso,
            })
        if not events:
            return [], copy.deepcopy(proj), copy.deepcopy(state)
        proj["updated_at"] = now_iso
        _sync_project_pack_mirrors(proj)
        _persist(target, pdir, proj, state)
        log_path = _pack_events_path(pdir, pid)
        # Generic JSONL reader shared with the fence-event log.
        previous = _read_fence_events_unlocked(log_path)
        _atomic_write_jsonl(log_path, previous + events)
    return copy.deepcopy(events), copy.deepcopy(proj), copy.deepcopy(state)


def maybe_auto_failover_project(
    project_id, *, pack_quotas=None, spend_guard=None, profiles_by_id=None, now=None,
    path=None, projects_dir=None,
) -> tuple[dict | None, dict, dict, dict]:
    """Auto-fail a project when its policy allows it and its primary Pack is over quota.

    Returns ``(event_or_none, evaluation, project, full_state)``; the event is
    ``None`` when nothing was triggered or the policy forbids automatic
    failover, in which case ``evaluation`` still carries the banner reason.

    wp-4y0.41: a standby Pack that cannot seat a Lead Alpha (no
    ``lead_thread_id`` and no ``lead_alpha_handle``) is never auto-promoted;
    the evaluation then carries ``auto_failover_skip_reason =
    "standby_pack_has_no_lead"`` and nothing is mutated. Manual failover via
    :func:`failover_project_pack` is unaffected. A single-pack project never
    auto-mutates ``model_stack_id`` either.

    wp-bl9.4 engine order (one tick):

    1. :func:`recover_exhausted_packs` runs first — Packs whose quota healed
       go back to ``standby`` so this tick can choose (or skip) them; the
       evaluation carries ``recovered_packs``.
    2. The most recent ``pack_failover`` audit timestamp seeds the ping-pong
       cooldown (``last_failover_at``); hard exhaustion bypasses it.
    3. :func:`evaluate_project_failover` runs with ``require_pack_lead=True``
       and the same ``now`` so recovery and evaluation agree.
    4. The failover records the exhausted window/reset time and whether it was
       an emergency-standby promotion.
    """
    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    pid = _clean_project_id(project_id)

    recovered_events, proj, state = recover_exhausted_packs(
        project_id,
        pack_quotas=pack_quotas,
        spend_guard=spend_guard,
        profiles_by_id=profiles_by_id,
        now=now,
        path=target,
        projects_dir=pdir,
    )
    last_failover_at = _latest_pack_failover_at(pdir, pid)

    eval_res = evaluate_project_failover(
        proj,
        pack_quotas=pack_quotas,
        spend_guard=spend_guard,
        profiles_by_id=profiles_by_id,
        require_pack_lead=True,
        now=now,
        last_failover_at=last_failover_at,
    )
    eval_res["recovered_packs"] = [e["pack_id"] for e in recovered_events]
    # wp-4y0.47: a paused/archived project's Pack roster is a human decision —
    # the automatic engine never promotes a Pack for them.
    proj_status = str(proj.get("status") or "").strip().lower()
    if proj_status in ("paused", "archived"):
        eval_res["should_auto_failover"] = False
        eval_res["auto_failover_skip_reason"] = (
            eval_res.get("auto_failover_skip_reason") or f"project_{proj_status}"
        )
        return None, eval_res, copy.deepcopy(proj), copy.deepcopy(state)
    if not eval_res.get("should_auto_failover"):
        if eval_res.get("standby_pack_has_no_lead"):
            # wp-4y0.41: refuse (non-mutating) to strand auto-resume on a
            # seatless standby Pack; the banner/UI keeps showing the candidate
            # for a human, but the engine will not promote a null-lead Pack.
            eval_res["auto_failover_skip_reason"] = "standby_pack_has_no_lead"
        return None, eval_res, copy.deepcopy(proj), copy.deepcopy(state)

    event, updated_proj, updated_state = failover_project_pack(
        proj["id"],
        eval_res["next_pack_id"],
        reason=eval_res.get("reason") or "",
        drain_current_state=eval_res.get("drain_recommended_state") or "draining",
        actor="quota_failover_engine",
        trigger="auto_failover",
        quota_pct=eval_res.get("primary_peak_pct"),
        threshold_pct=eval_res.get("threshold_pct"),
        exhausted_window=eval_res.get("exhausted_window"),
        exhausted_resets_at=eval_res.get("exhausted_resets_at"),
        emergency_standby=bool(eval_res.get("emergency_standby")) or None,
        path=target,
        projects_dir=pdir,
    )
    return event, eval_res, updated_proj, updated_state


def maybe_auto_failback_project(
    project_id, *, pack_quotas=None, spend_guard=None, profiles_by_id=None, now=None,
    path=None, projects_dir=None, sessions=None,
) -> tuple[dict | None, dict, dict, dict]:
    """Auto-promote the highest-priority eligible standby Pack (wp-bl9.5 priority failback).

    Returns ``(event_or_none, evaluation, project, full_state)``; ``event`` is
    ``None`` when :func:`evaluate_project_failback` refuses, in which case the
    evaluation still carries ``skip_reason``. The promotion runs through
    :func:`failover_project_pack` with ``trigger="auto_failback"`` and
    ``drain_current_state="standby"`` — the demoted primary is healthy (that
    is why the project is failing back, not failing over), so it returns to
    ``standby`` with its threads, title and queued work intact rather than
    being drained or parked, and no second active Pack is left behind.

    This is the quiet counterpart of :func:`maybe_auto_failover_project`: it
    fires when the primary is healthy and a recovered higher-priority Pack
    outranks it (a healed fallback after a subscription upgrade, a standby
    re-seated by a human, a fresh install's preferred Pack coming online).
    Callers run the recovery sweep first (the failover tick does), so a Pack
    still marked ``quota_exhausted``/``draining`` is only promotable with
    recorded automatic evidence and a recovered live quota.

    ``sessions`` (a list of session dicts) arms the busy-thread deferral:
    while any in-flight turn sits on the current primary Pack the switch is
    skipped (``skip_reason="threads_busy"``) and the caller retries cleanly
    on the next background sweep. ``None`` leaves the guard inactive.
    """
    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")

    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p.get("id") == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {project_id}")
        last_failover_at, last_failover_trigger = _latest_pack_failover_provenance(pdir, pid)
        eval_res = evaluate_project_failback(
            proj,
            pack_quotas=pack_quotas,
            spend_guard=spend_guard,
            profiles_by_id=profiles_by_id,
            now=now,
            last_failover_at=last_failover_at,
            last_failover_trigger=last_failover_trigger,
            sessions=sessions,
        )
        proj_snapshot = copy.deepcopy(proj)
        state_snapshot = copy.deepcopy(state)

    if not eval_res.get("eligible"):
        return None, eval_res, proj_snapshot, state_snapshot

    event, updated_proj, updated_state = failover_project_pack(
        pid,
        eval_res["candidate_pack_id"],
        reason=eval_res.get("reason") or "",
        drain_current_state="standby",
        actor="quota_failover_engine",
        trigger="auto_failback",
        threshold_pct=eval_res.get("threshold_pct"),
        path=target,
        projects_dir=pdir,
    )
    eval_res["event_id"] = event.get("id")
    return event, eval_res, updated_proj, updated_state


def reorder_project_packs(
    project_id, pack_ids, *, promote_first=False, path=None, projects_dir=None
) -> tuple[dict, dict]:
    """Reassign Pack priorities to match ``pack_ids`` order and return (project, full_state).

    Listed Packs (by exact id or slug) take priorities ``1..n`` in the order
    given; any Pack omitted keeps its relative order after them. ``primary_pack_id``
    only moves when the project is in ``failover`` mode and ``promote_first=True``.
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    if not isinstance(pack_ids, (list, tuple)) or not pack_ids:
        raise ValueError("pack_ids must be a non-empty list of pack ids or slugs")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        packs = proj.get("packs") if isinstance(proj.get("packs"), list) else []
        if not packs:
            raise ValueError("Project has no packs to reorder")

        ordered: list = []
        seen_ids: set = set()
        for ref in pack_ids:
            pack = get_project_pack(proj, ref)
            if pack is None:
                raise LookupError(f"Pack not found: {ref}")
            if pack["id"] in seen_ids:
                continue
            seen_ids.add(pack["id"])
            ordered.append(pack)
        if not ordered:
            raise ValueError("pack_ids must identify at least one pack of the project")

        remaining = [
            p
            for _idx, p in sorted(
                ((i, p) for i, p in enumerate(packs) if p.get("id") not in seen_ids),
                key=lambda entry: (_coerce_int(entry[1].get("priority"), 99, 1, 99), entry[0]),
            )
        ]
        new_order = ordered + remaining
        for idx, pack in enumerate(new_order):
            pack["priority"] = idx + 1
        proj["packs"] = new_order

        policy = proj.get("pack_policy") if isinstance(proj.get("pack_policy"), dict) else {}
        if promote_first and str(policy.get("mode") or "").strip().lower() == "failover":
            proj["primary_pack_id"] = new_order[0]["id"]

        _sync_project_pack_mirrors(proj)
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)
        return copy.deepcopy(proj), copy.deepcopy(state)


def select_pack_for_bead(
    project, labels=None, *, pack_quotas=None, running_by_pack=None, profiles_by_id=None
) -> dict:
    """Route a Bead to the right Pack by explicit ``pack:`` label, affinity, then spare capacity.

    In ``simultaneous`` mode every active Pack competes: an explicit
    ``pack:<slug>``/``pack:<id>`` label wins outright, then the active Pack with
    the most ``label_affinity`` hits, then the Pack with the most spare
    concurrency. In ``single``/``failover`` mode the primary Pack always wins.
    """
    proj = project if isinstance(project, dict) else {}
    packs = [p for p in (proj.get("packs") or []) if isinstance(p, dict) and p.get("id")]
    primary = _select_primary_pack(packs, proj.get("primary_pack_id"))

    label_list = []
    if isinstance(labels, str):
        raw_labels = labels.split(",")
    elif isinstance(labels, (list, tuple, set, frozenset)):
        raw_labels = list(labels)
    else:
        raw_labels = []
    for item in raw_labels:
        token = str(item or "").strip().lower()
        if token and token not in label_list:
            label_list.append(token)

    policy = proj.get("pack_policy") if isinstance(proj.get("pack_policy"), dict) else {}
    mode = str(policy.get("mode") or "single").strip().lower()
    running_map = running_by_pack if isinstance(running_by_pack, dict) else {}

    def _quota_healthy(pack):
        quota = _resolve_pack_quota(
            pack, pack_quotas=pack_quotas, profiles_by_id=profiles_by_id
        )
        return bool(quota.get("healthy", True))

    def _result(chosen, match_reason, matched_labels):
        return {
            "pack_id": chosen["id"],
            "pack_slug": chosen.get("slug"),
            "pack_name": chosen.get("name"),
            "pack_color": chosen.get("color"),
            "match_reason": match_reason,
            "matched_labels": matched_labels,
            "worktree_prefix": f"{chosen.get('slug') or 'pack'}-",
        }

    # Step 1: an explicit ``pack:<slug>`` / ``pack:<id>`` label short-circuits routing.
    for label in label_list:
        if not label.startswith("pack:"):
            continue
        ref = label.split(":", 1)[1].strip()
        if not ref:
            continue
        for pack in packs:
            if ref in (str(pack.get("id") or "").lower(), str(pack.get("slug") or "").lower()):
                if str(pack.get("state") or "").strip().lower() not in ("paused", "quota_exhausted"):
                    return _result(pack, "explicit_label", [label])

    active_packs = [p for p in packs if str(p.get("state") or "").strip().lower() == "active"]

    if mode == "simultaneous" and len(active_packs) >= 2:
        scored = []
        for idx, pack in enumerate(active_packs):
            affinity = [t for t in (pack.get("label_affinity") or []) if str(t or "").lower() in label_list]
            running = _coerce_int(running_map.get(pack.get("id"), 0), 0, 0, 10000)
            cap = _coerce_int(pack.get("concurrency_cap"), 3, 1, 50)
            scored.append(
                {
                    "pack": pack,
                    "idx": idx,
                    "affinity": affinity,
                    "spare": cap - running,
                    "healthy": _quota_healthy(pack),
                    "priority": _coerce_int(pack.get("priority"), 99, 1, 99),
                }
            )
        matching = [s for s in scored if s["affinity"]]
        if matching:
            healthy_matching = [s for s in matching if s["healthy"]]
            pool = healthy_matching or matching
            best = max(pool, key=lambda s: (s["healthy"], len(s["affinity"]), s["spare"], -s["priority"]))
            return _result(best["pack"], "label_affinity", list(best["affinity"]))
        best = max(scored, key=lambda s: (s["healthy"], s["spare"], -s["priority"]))
        return _result(best["pack"], "capacity_fallback", [])

    chosen = primary or (packs[0] if packs else None)
    if chosen is None:
        return {
            "pack_id": None,
            "pack_slug": None,
            "pack_name": None,
            "pack_color": None,
            "match_reason": "none",
            "matched_labels": [],
            "worktree_prefix": "pack-",
        }
    return _result(chosen, "primary", [])



def list_pack_events(project_id, *, limit=50, path=None, projects_dir=None) -> list[dict]:
    """List a project's pack audit events newest-first, capped at ``limit``."""
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    pdir = _resolve_projects_dir(projects_dir, _resolve_path(path))
    log_path = _pack_events_path(pdir, pid)
    with _PROJECTS_LOCK:
        state = load_projects_state(path=path, projects_dir=pdir)
        if not any(p["id"] == pid for p in state["projects"]):
            raise LookupError(f"Project not found: {pid}")
        events = _read_fence_events_unlocked(log_path)
    limit = _coerce_int(limit, 50, 1, 500)
    return list(reversed(events))[:limit]


def merge_projects(
    target_project_id,
    source_project_ids,
    *,
    pack_assignments=None,
    dry_run=False,
    pack_policy_mode=None,
    path=None,
    projects_dir=None,
) -> dict:
    """Zero-loss consolidation: fold every source project into ``target_project_id``.

    Each source Pack becomes a Pack of the target (the source's primary Pack
    first, optionally renamed or re-stated through ``pack_assignments``), every
    thread of a source is remapped onto the target, and the sidecar stores
    (beads links, permission rules/audit, inbox messages, project memory) are
    unioned rather than replaced. With ``dry_run=True`` nothing is written and
    a ``preview`` of the merged project plus per-store counters is returned.

    A real merge writes an atomic pre-merge backup under
    ``<pdir>/_merge_backups/``, persists the merged target, re-reads the
    manifest and the index to verify every folded Pack, alias and thread
    mapping landed, and only then archives each source directory under
    ``<pdir>/_archived_merged/``. A failed verification raises ``RuntimeError``
    and leaves the source directories in place.
    """
    target_pid = _clean_project_id(target_project_id)
    if not target_pid:
        raise LookupError("Project not found")
    if not isinstance(source_project_ids, (list, tuple)):
        raise ValueError("source_project_ids must be a non-empty list of project ids")
    source_ids: list = []
    for item in source_project_ids:
        sid = _clean_project_id(item)
        if not sid:
            raise ValueError(f"Invalid source project id: {item!r}")
        if sid not in source_ids:
            source_ids.append(sid)
    if not source_ids:
        raise ValueError("source_project_ids must be a non-empty list of project ids")
    if target_pid in source_ids:
        raise ValueError("Target project cannot also be a source project")
    pack_assignments = pack_assignments if isinstance(pack_assignments, dict) else {}
    policy_mode = None
    if pack_policy_mode is not None:
        policy_mode = str(pack_policy_mode).strip().lower()
        if policy_mode not in VALID_PACK_MODES:
            raise ValueError(f"Invalid pack_policy_mode '{pack_policy_mode}'; expected one of {VALID_PACK_MODES}")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        by_id = {p["id"]: p for p in state["projects"]}
        target_proj = by_id.get(target_pid)
        if target_proj is None:
            raise LookupError(f"Project not found: {target_pid}")
        source_projects = []
        for sid in source_ids:
            src = by_id.get(sid)
            if src is None:
                raise LookupError(f"Project not found: {sid}")
            source_projects.append(src)

        # ---- Compute the consolidated state entirely in memory first. ----
        merged_target = copy.deepcopy(target_proj)
        new_tp = dict(state["thread_projects"])
        packs = merged_target.get("packs")
        if not isinstance(packs, list):
            packs = []
            merged_target["packs"] = packs
        used_pack_ids = {p["id"] for p in packs}
        used_pack_slugs = [p["slug"] for p in packs]
        thread_packs = merged_target.get("thread_packs")
        if not isinstance(thread_packs, dict):
            thread_packs = {}
            merged_target["thread_packs"] = thread_packs
        target_aliases = merged_target.get("legacy_slug_aliases")
        if not isinstance(target_aliases, list):
            target_aliases = []
            merged_target["legacy_slug_aliases"] = target_aliases
        target_slug = str(merged_target.get("slug") or "").strip().lower()

        def _inbox_messages(raw_data):
            """Accept both inbox.json shapes (bare list or {"messages": [...]})."""
            if isinstance(raw_data, list):
                return [m for m in raw_data if isinstance(m, dict)]
            if isinstance(raw_data, dict):
                msgs = raw_data.get("messages")
                if isinstance(msgs, list):
                    return [m for m in msgs if isinstance(m, dict)]
            return []

        target_links_data = _read_json_file(pdir / target_pid / "beads-links.json")
        merged_links = target_links_data.get("links")
        merged_links = copy.deepcopy(merged_links) if isinstance(merged_links, dict) else {}
        target_perms_data = _read_json_file(pdir / target_pid / "permissions.json")
        raw_rules = target_perms_data.get("rules")
        merged_perm_rules = [r for r in raw_rules if isinstance(r, dict)] if isinstance(raw_rules, list) else []
        raw_audit = target_perms_data.get("audit")
        merged_perm_audit = [e for e in raw_audit if isinstance(e, dict)] if isinstance(raw_audit, list) else []
        target_inbox_data = _read_json_file(pdir / target_pid / "inbox.json")
        merged_inbox = _inbox_messages(target_inbox_data)

        packs_added: list = []
        remapped_tids: list = []
        threads_remapped = 0
        beads_links_merged = 0
        permission_rules_merged = 0
        inbox_messages_merged = 0
        aliases_added: list = []
        seen_msg_ids = {str(m.get("id") or "") for m in merged_inbox if str(m.get("id") or "")}
        seen_rule_keys = {str(r.get("rule") or "").strip() for r in merged_perm_rules}
        seen_audit_ids = {str(e.get("id") or "") for e in merged_perm_audit if str(e.get("id") or "")}

        for src in source_projects:
            src_pid = src["id"]
            cfg_raw = pack_assignments.get(src_pid)
            assign_cfg = cfg_raw if isinstance(cfg_raw, dict) else {}
            src_packs = src.get("packs") if isinstance(src.get("packs"), list) else []
            src_thread_packs = src.get("thread_packs") if isinstance(src.get("thread_packs"), dict) else {}
            src_to_new_pack: dict = {}
            # wp-bl9.3: registered seat thread -> folded Pack id, so seat
            # threads keep their Pack attribution (and project attribution)
            # across the fold even when neither legacy map tracked them.
            seat_thread_to_new_pack: dict = {}

            # Fold the source's Packs into the target (primary Pack first).
            for sp in src_packs:
                if not isinstance(sp, dict):
                    continue
                raw_p = copy.deepcopy(sp)
                is_primary_src = (sp.get("id") == src.get("primary_pack_id")) or len(src_packs) == 1
                if is_primary_src:
                    for key in ("name", "slug", "color", "state", "priority", "concurrency_cap", "label_affinity", "id"):
                        if key in assign_cfg:
                            raw_p[key] = assign_cfg[key]
                    if "state" not in assign_cfg:
                        raw_p["state"] = "active" if policy_mode == "simultaneous" else "standby"
                    if "slug" not in assign_cfg and str(raw_p.get("slug") or "") in used_pack_slugs:
                        raw_p["slug"] = _unique_slug(f"{raw_p['slug']}-{src['slug']}", used_pack_slugs)
                    pack_id = _clean_pack_id(raw_p.get("id"))
                    if pack_id and pack_id in used_pack_ids:
                        # Drop the explicit id so _normalize_pack_record regenerates a unique one.
                        raw_p["id"] = None
                    legacy = list(raw_p.get("legacy_slugs") or [])
                    legacy.append(src.get("slug"))
                    legacy.extend(src.get("legacy_slug_aliases") or [])
                    raw_p["legacy_slugs"] = legacy
                new_p = _normalize_pack_record(
                    raw_p,
                    idx=len(packs),
                    strict=False,
                    used_pack_ids=used_pack_ids,
                    used_pack_slugs=used_pack_slugs,
                    fallback_color=src.get("color"),
                )
                if new_p is None:
                    continue
                packs.append(new_p)
                packs_added.append(new_p["id"])
                src_to_new_pack[str(sp.get("id") or "")] = new_p["id"]
                for seat in _pack_seats(new_p):
                    seat_tid = str(seat.get("thread_id") or "").strip()
                    if seat_tid:
                        seat_thread_to_new_pack[seat_tid] = new_p["id"]

            folded_ids = list(src_to_new_pack.values())
            folded_primary_pack_id = src_to_new_pack.get(src.get("primary_pack_id")) or (
                folded_ids[0] if folded_ids else None
            )

            # Keep the source project reachable by its old slug(s).
            for alias in [src.get("slug")] + list(src.get("legacy_slug_aliases") or []):
                token = _normalize_explicit_slug(alias)
                if not token or token in RESERVED_PROJECT_SLUGS or token == target_slug or token in target_aliases:
                    continue
                if len(target_aliases) >= 32:
                    break
                target_aliases.append(token)
                aliases_added.append(token)

            # Union extra_dirs by normalized path; ``rw`` wins over ``ro``.
            extra = merged_target.get("extra_dirs")
            if not isinstance(extra, list):
                extra = []
                merged_target["extra_dirs"] = extra
            dir_index: dict = {}
            for entry in extra:
                if isinstance(entry, dict) and str(entry.get("path") or "").strip():
                    key = str(entry["path"]).lower() if os.name == "nt" else str(entry["path"])
                    dir_index.setdefault(key, entry)
            src_extra = src.get("extra_dirs") if isinstance(src.get("extra_dirs"), list) else []
            for entry in src_extra:
                if not isinstance(entry, dict):
                    continue
                path_val = str(entry.get("path") or "").strip()
                if not path_val:
                    continue
                key = path_val.lower() if os.name == "nt" else path_val
                mode = str(entry.get("mode") or "ro").strip().lower()
                if mode not in VALID_EXTRA_DIR_MODES:
                    mode = "ro"
                if key in dir_index:
                    if mode == "rw":
                        dir_index[key] = {"path": dir_index[key]["path"], "mode": "rw"}
                else:
                    dir_index[key] = {"path": path_val, "mode": mode}
            merged_target["extra_dirs"] = list(dir_index.values())

            # Union permission-delegation presets (canonical order).
            delegation = merged_target.get("permission_delegation")
            if not isinstance(delegation, dict):
                delegation = dict(DEFAULT_PERMISSION_DELEGATION)
                merged_target["permission_delegation"] = delegation
            src_delegation = src.get("permission_delegation")
            src_presets = src_delegation.get("presets") if isinstance(src_delegation, dict) else None
            presets = list(delegation.get("presets") or [])
            for name in src_presets or []:
                token = str(name or "").strip()
                if token and token in VALID_PERMISSION_PRESETS and token not in presets:
                    presets.append(token)
            presets.sort(key=lambda n: _PRESET_ORDER.get(n, len(_PRESET_ORDER)))
            delegation["presets"] = presets

            # Remap every thread of the source onto the target.
            remap_tids = set()
            for tid, mapped_pid in state["thread_projects"].items():
                if mapped_pid == src_pid:
                    remap_tids.add(tid)
            remap_tids.update(str(tid) for tid in src_thread_packs if str(tid or "").strip())
            # wp-bl9.3: seat threads are remapped too, even when neither
            # legacy map tracked them, so no registered seat loses its
            # Project attribution through the fold.
            remap_tids.update(seat_thread_to_new_pack.keys())
            for tid in sorted(remap_tids):
                new_tp[tid] = target_pid
                orig_pack_id = src_thread_packs.get(tid)
                mapped_pack_id = (
                    seat_thread_to_new_pack.get(tid)
                    or src_to_new_pack.get(orig_pack_id)
                    or folded_primary_pack_id
                )
                if mapped_pack_id:
                    thread_packs[tid] = mapped_pack_id
                threads_remapped += 1
                remapped_tids.append(tid)

            # Union the beads-links sidecar (target wins on conflicts, gaps filled).
            src_links_data = _read_json_file(pdir / src_pid / "beads-links.json")
            src_links = src_links_data.get("links")
            if not isinstance(src_links, dict):
                src_links = {}
            for bid, lrec in src_links.items():
                if not isinstance(lrec, dict):
                    continue
                lpack = src_to_new_pack.get(lrec.get("pack_id")) or folded_primary_pack_id
                if bid not in merged_links:
                    new_rec = copy.deepcopy(lrec)
                    if lpack:
                        new_rec["pack_id"] = lpack
                    merged_links[bid] = new_rec
                    beads_links_merged += 1
                    continue
                tgt_rec = merged_links[bid]
                if not isinstance(tgt_rec, dict):
                    continue
                tgt_tids = tgt_rec.get("thread_ids")
                merged_thread_ids = list(tgt_tids) if isinstance(tgt_tids, list) else []
                src_tids = lrec.get("thread_ids")
                if isinstance(src_tids, list):
                    for t in src_tids:
                        if t not in merged_thread_ids:
                            merged_thread_ids.append(t)
                tgt_rec["thread_ids"] = merged_thread_ids
                for field in ("pr_number", "pr_url", "branch", "pr_repo", "ci_status", "active_beta_id"):
                    if tgt_rec.get(field) in (None, "") and lrec.get(field) not in (None, ""):
                        tgt_rec[field] = lrec.get(field)
                if lpack and not tgt_rec.get("pack_id"):
                    tgt_rec["pack_id"] = lpack
                beads_links_merged += 1

            # Union the permission rules/audit sidecars.
            src_perms_data = _read_json_file(pdir / src_pid / "permissions.json")
            src_rules = src_perms_data.get("rules")
            if isinstance(src_rules, list):
                for rule in src_rules:
                    if not isinstance(rule, dict):
                        continue
                    key = str(rule.get("rule") or "").strip()
                    if key in seen_rule_keys:
                        continue
                    seen_rule_keys.add(key)
                    merged_perm_rules.append(copy.deepcopy(rule))
                    permission_rules_merged += 1
            src_audit = src_perms_data.get("audit")
            if isinstance(src_audit, list):
                for entry in src_audit:
                    if not isinstance(entry, dict):
                        continue
                    eid = str(entry.get("id") or "")
                    if eid and eid in seen_audit_ids:
                        continue
                    if eid:
                        seen_audit_ids.add(eid)
                    merged_perm_audit.append(copy.deepcopy(entry))
            if len(merged_perm_audit) > 500:
                merged_perm_audit = merged_perm_audit[-500:]

            # Union the inbox sidecar (deduped by message id).
            src_inbox_data = _read_json_file(pdir / src_pid / "inbox.json")
            for msg in _inbox_messages(src_inbox_data):
                mid = str(msg.get("id") or "")
                if mid and mid in seen_msg_ids:
                    continue
                if mid:
                    seen_msg_ids.add(mid)
                new_msg = copy.deepcopy(msg)
                orig_to = str(new_msg.get("to_pack_id") or "").strip()
                if orig_to:
                    mapped = src_to_new_pack.get(orig_to)
                    if mapped:
                        new_msg["to_pack_id"] = mapped
                elif folded_primary_pack_id:
                    new_msg["to_pack_id"] = folded_primary_pack_id
                new_msg["merged_from_project_id"] = src_pid
                merged_inbox.append(new_msg)
                inbox_messages_merged += 1

        merged_inbox.sort(key=lambda m: str(m.get("created_at") or ""))

        policy = merged_target.get("pack_policy")
        if not isinstance(policy, dict):
            policy = dict(DEFAULT_PACK_POLICY)
            merged_target["pack_policy"] = policy
        if policy_mode:
            policy["mode"] = policy_mode
        elif policy.get("mode") == "single" and len(packs) >= 2:
            active_count = sum(1 for p in packs if p.get("state") == "active")
            policy["mode"] = "simultaneous" if active_count >= 2 else "failover"

        _sync_project_pack_mirrors(merged_target)
        merged_target["updated_at"] = now

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "target_project_id": target_pid,
                "source_project_ids": list(source_ids),
                "preview": {
                    "project": copy.deepcopy(merged_target),
                    "packs_added": list(packs_added),
                    "threads_remapped": threads_remapped,
                    "beads_links_merged": beads_links_merged,
                    "permission_rules_merged": permission_rules_merged,
                    "inbox_messages_merged": inbox_messages_merged,
                    "aliases_added": list(aliases_added),
                },
            }

        # ---- Real merge: backup, persist sidecars + project, verify, archive. ----
        ts_compact = re.sub(r"[^0-9]", "", now) or now
        backup_path = pdir / "_merge_backups" / f"merge-{ts_compact}-{target_pid}.json"
        backup = {
            "version": 1,
            "kind": "project_merge",
            "created_at": now,
            "target_project_id": target_pid,
            "source_project_ids": list(source_ids),
            "thread_projects": copy.deepcopy(state["thread_projects"]),
            "projects": {target_pid: copy.deepcopy(target_proj)},
            "sidecars": {
                target_pid: {
                    "beads-links.json": target_links_data,
                    "permissions.json": target_perms_data,
                    "inbox.json": target_inbox_data,
                }
            },
        }
        for src in source_projects:
            src_pid = src["id"]
            backup["projects"][src_pid] = copy.deepcopy(src)
            backup["sidecars"][src_pid] = {
                "beads-links.json": _read_json_file(pdir / src_pid / "beads-links.json"),
                "permissions.json": _read_json_file(pdir / src_pid / "permissions.json"),
                "inbox.json": _read_json_file(pdir / src_pid / "inbox.json"),
            }
        _atomic_write_json(backup_path, backup)

        if merged_links:
            _atomic_write_json(
                pdir / target_pid / "beads-links.json",
                {"version": 1, "project_id": target_pid, "links": merged_links},
            )
        if merged_perm_rules or merged_perm_audit:
            _atomic_write_json(
                pdir / target_pid / "permissions.json",
                {"version": 1, "project_id": target_pid, "rules": merged_perm_rules, "audit": merged_perm_audit},
            )
        if merged_inbox:
            _atomic_write_json(
                pdir / target_pid / "inbox.json",
                {"version": 1, "project_id": target_pid, "messages": merged_inbox},
            )
        target_memory = pdir / target_pid / "memory.md"
        if not target_memory.is_file():
            for src in source_projects:
                cand = pdir / src["id"] / "memory.md"
                if cand.is_file():
                    target_memory.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(cand, target_memory)
                    break

        source_id_set = set(source_ids)
        new_projects = [
            merged_target if p["id"] == target_pid else p
            for p in state["projects"]
            if p["id"] not in source_id_set
        ]
        new_state = {"projects": new_projects, "thread_projects": new_tp}
        _persist(target, pdir, merged_target, new_state)

        # Verify the write landed before anything is archived away.
        problems: list = []
        manifest_back = _read_json_file(pdir / target_pid / "project.json")
        index_back = _read_json_file(target)
        if _clean_project_id(manifest_back.get("id")) != target_pid:
            problems.append("re-read manifest is missing the target project")
        index_projects = index_back.get("projects") if isinstance(index_back.get("projects"), list) else []
        index_ids = {_clean_project_id(p.get("id")) for p in index_projects if isinstance(p, dict)}
        if target_pid not in index_ids:
            problems.append("target project missing from the re-read index")
        for sid in source_ids:
            if sid in index_ids:
                problems.append(f"source project still listed in the re-read index: {sid}")
        manifest_packs = {p.get("id") for p in manifest_back.get("packs") or [] if isinstance(p, dict)}
        for pack_id in packs_added:
            if pack_id not in manifest_packs:
                problems.append(f"folded pack missing from the re-read manifest: {pack_id}")
        manifest_aliases = {str(a or "") for a in manifest_back.get("legacy_slug_aliases") or []}
        for alias in aliases_added:
            if alias not in manifest_aliases:
                problems.append(f"alias missing from the re-read manifest: {alias}")
        index_thread_map = index_back.get("thread_projects")
        if not isinstance(index_thread_map, dict):
            index_thread_map = {}
        for tid in remapped_tids:
            if str(index_thread_map.get(tid) or "") != target_pid:
                problems.append(f"thread not remapped in the re-read index: {tid}")
        if problems:
            raise RuntimeError(
                "merge_projects verification failed; source projects were NOT archived: "
                + "; ".join(problems)
            )

        archive_root = pdir / "_archived_merged"
        for src in source_projects:
            src_pid = src["id"]
            src_dir = pdir / src_pid
            if not src_dir.is_dir():
                continue
            archive_root.mkdir(parents=True, exist_ok=True)
            dest = archive_root / f"{ts_compact}-{src_pid}"
            if dest.exists():
                dest = archive_root / f"{ts_compact}-{src_pid}-{uuid.uuid4().hex[:6]}"
            shutil.move(str(src_dir), str(dest))

        return {
            "ok": True,
            "dry_run": False,
            "target_project_id": target_pid,
            "source_project_ids": list(source_ids),
            "backup_path": str(backup_path),
            "project": copy.deepcopy(merged_target),
            "projects": copy.deepcopy(new_projects),
            "thread_projects": copy.deepcopy(new_tp),
            "summary": {
                "packs_added": list(packs_added),
                "threads_remapped": threads_remapped,
                "beads_links_merged": beads_links_merged,
                "permission_rules_merged": permission_rules_merged,
                "inbox_messages_merged": inbox_messages_merged,
                "aliases_added": list(aliases_added),
            },
        }


def assign_thread_project(thread_id, project_id, *, pack_id=None, path=None, projects_dir=None) -> dict:
    """Assign (or clear when project_id is empty/None) a thread's project.

    ``pack_id`` optionally pins the thread to one Pack of the target project
    (by id, slug or legacy slug); by default the thread joins the primary Pack.
    Clearing or moving the thread off an old project also drops it from that
    project's ``thread_packs``.
    """
    tid = _clean_str(thread_id, 240)
    if not tid:
        raise ValueError("thread_id is required")
    pid = _clean_project_id(project_id or "") if str(project_id or "").strip() else ""

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        old_pid = _clean_project_id(state["thread_projects"].get(tid) or "")
        if not pid:
            state["thread_projects"].pop(tid, None)
            if old_pid:
                old_proj = next((p for p in state["projects"] if p["id"] == old_pid), None)
                if old_proj is not None:
                    if isinstance(old_proj.get("thread_packs"), dict):
                        old_proj["thread_packs"].pop(tid, None)
                    old_proj["updated_at"] = now
                    _persist(target, pdir, old_proj, state)
                    return copy.deepcopy(state)
            _atomic_write_json(target, state)
            return copy.deepcopy(state)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        if old_pid and old_pid != pid:
            old_proj = next((p for p in state["projects"] if p["id"] == old_pid), None)
            if old_proj is not None and isinstance(old_proj.get("thread_packs"), dict):
                old_proj["thread_packs"].pop(tid, None)
                old_proj["updated_at"] = now
                _atomic_write_json(pdir / old_pid / "project.json", old_proj)
        state["thread_projects"][tid] = pid
        if pack_id and str(pack_id).strip():
            target_pack = get_project_pack(proj, pack_id)
            if target_pack is None:
                raise LookupError(f"Pack not found: {pack_id}")
        else:
            target_pack = get_primary_pack(proj)
        if target_pack is not None:
            thread_packs = proj.get("thread_packs")
            if not isinstance(thread_packs, dict):
                thread_packs = {}
            thread_packs[tid] = target_pack["id"]
            proj["thread_packs"] = thread_packs
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)
        return copy.deepcopy(state)


def get_project(project_id, *, path=None, projects_dir=None, include_overrides=True):
    """Return one project (with safe in-repo overrides applied) or ``None``."""
    pid = _clean_project_id(project_id)
    if not pid:
        return None
    state = load_projects_state(path=path, projects_dir=projects_dir)
    proj = next((p for p in state["projects"] if p["id"] == pid), None)
    if proj is None:
        return None
    if include_overrides:
        effective, applied = apply_in_repo_overrides(proj)
        effective["effective_overrides"] = applied
        return effective
    return proj


def get_primary_pack(project: dict):
    """Return the project's primary Pack (the one the top-level mirrors follow), or ``None``."""
    if not isinstance(project, dict):
        return None
    return _select_primary_pack(project.get("packs") or [], project.get("primary_pack_id"))


def get_project_pack(project: dict, pack_ref):
    """Resolve one Pack of ``project`` by exact id, case-insensitive slug, or legacy slug."""
    if not isinstance(project, dict):
        return None
    ref = str(pack_ref or "").strip().lstrip("#").strip()
    if not ref:
        return None
    packs = project.get("packs") or []
    for pack in packs:
        if pack.get("id") == ref:
            return pack
    lowered = ref.lower()
    for pack in packs:
        if str(pack.get("slug") or "").lower() == lowered:
            return pack
    for pack in packs:
        legacy = {str(s or "").lower() for s in pack.get("legacy_slugs") or ()}
        if lowered in legacy:
            return pack
    return None


def list_pack_domain_alphas(pack) -> list:
    """The effective domain-Alpha seats of a Pack, in registration order (wp-bl9.3).

    A Pack that registered ``domain_alphas`` returns its seats (copies), each
    carrying ``is_default``. A legacy Pack without registered seats derives
    exactly one effective seat from its ``lead_alpha_handle`` /
    ``lead_thread_id`` fields (``role="alpha"``, no domain, the Pack's own
    model stack), so single-Alpha Packs work without migration. Returns ``[]`
    when a legacy Pack carries no lead binding at all.

    Purely descriptive: seat fields (including ``role``) are registration
    metadata and never grant authority — the existing Tier-3 model-stack
    authorization path stays the single source of truth.
    """
    if not isinstance(pack, dict):
        return []
    seats = _pack_seats(pack)
    if seats:
        default_handle = _resolve_pack_default_seat_handle(
            pack.get("default_alpha"), pack.get("lead_alpha_handle"), seats
        )
        out = []
        for seat in seats:
            item = dict(seat)
            item["is_default"] = item.get("handle") == default_handle
            out.append(item)
        return out
    # Legacy single-Alpha Pack: derive the effective seat from the lead fields.
    handle = _normalize_handle(pack.get("lead_alpha_handle")) or ""
    thread_id = _clean_str(pack.get("lead_thread_id") or "", 240) or None
    if not handle and not thread_id:
        return []
    return [
        {
            "handle": handle,
            "domain": "",
            "label_affinity": [],
            "labels": [],
            "thread_id": thread_id,
            "model_stack_id": _normalize_model_stack_id(pack.get("model_stack_id")),
            "role": "alpha",
            "is_default": True,
        }
    ]


def resolve_pack_default_domain_alpha(pack):
    """The default domain-Alpha seat of a Pack, or ``None`` when it has none.

    Deterministic (see :func:`_resolve_pack_default_seat_handle`): the declared
    ``default_alpha`` wins, then the ``lead_alpha_handle`` mirror, then the
    first seat in registration order. Legacy Packs derive their single seat
    from the lead fields. Returns a copy — mutating it cannot touch the record.
    """
    seats = list_pack_domain_alphas(pack)
    if not seats:
        return None
    return next((s for s in seats if s.get("is_default")), seats[0])


def list_project_domain_alphas(project) -> list:
    """Effective domain-Alpha seats across a project's Packs (wp-bl9.3).

    The primary Pack comes first, then the remaining Packs in registration
    order. Each seat is a copy of the Pack-level entry (see
    :func:`list_pack_domain_alphas`) enriched with its Pack/Project
    association: ``pack_id``, ``pack_slug``, ``project_id`` and
    ``is_primary_pack``. This is the enumeration the Bridge/cutover/Pulse
    phases route by; seat fields never grant authority.
    """
    if not isinstance(project, dict):
        return []
    pid = str(project.get("id") or "")
    packs = [p for p in (project.get("packs") or []) if isinstance(p, dict)]
    primary = get_primary_pack(project)
    ordered = ([primary] if primary is not None else []) + [p for p in packs if p is not primary]
    out = []
    for pack in ordered:
        for seat in list_pack_domain_alphas(pack):
            seat["pack_id"] = pack.get("id")
            seat["pack_slug"] = pack.get("slug") or ""
            seat["project_id"] = pid
            seat["is_primary_pack"] = primary is not None and pack is primary
            out.append(seat)
    return out


def resolve_default_domain_alpha(project):
    """The project's default domain-Alpha seat, or ``None`` (wp-bl9.3).

    The default seat of the primary Pack (the one the project-level
    ``lead_alpha_handle`` / ``lead_thread_id`` mirrors follow), enriched with
    the same association fields as :func:`list_project_domain_alphas`. Never
    falls through to another Pack: a project whose primary Pack has no seat
    has no default, exactly like its mirrors. Deterministic, authority-free.
    """
    if not isinstance(project, dict):
        return None
    primary = get_primary_pack(project)
    if primary is None:
        return None
    seat = resolve_pack_default_domain_alpha(primary)
    if seat is None:
        return None
    seat["pack_id"] = primary.get("id")
    seat["pack_slug"] = primary.get("slug") or ""
    seat["project_id"] = str(project.get("id") or "")
    seat["is_primary_pack"] = True
    return seat


def resolve_project_and_pack(target, *, pack_ref=None, path=None, projects_dir=None):
    """Resolve a ``<project>`` or ``<project>/<pack>`` reference to ``(project, pack)``.

    ``target`` may carry a leading ``#`` and an inline ``/<pack>`` suffix;
    ``pack_ref`` (when given) wins over the inline suffix. Projects match by
    exact id, case-insensitive slug, or legacy slug alias. When the project
    matched only via a legacy alias, the alias picks the Pack too: first a Pack
    claiming it as a legacy slug, then one whose slug equals or suffix-matches
    the alias. Returns ``(None, None)`` when nothing matches.
    """
    raw = str(target or "").strip().lstrip("#").strip()
    if not raw:
        return None, None
    if "/" in raw:
        proj_part, inline_pack = raw.split("/", 1)
    else:
        proj_part, inline_pack = raw, ""
    want_pack = str(pack_ref or "").strip() or inline_pack.strip() or None
    proj_part = proj_part.strip()
    if not proj_part:
        return None, None

    state = load_projects_state(path=path, projects_dir=projects_dir)
    lowered = proj_part.lower()
    match = None
    matched_by_alias = False
    for proj in state["projects"]:
        if proj.get("id") == proj_part:
            match = proj
            break
    if match is None:
        for proj in state["projects"]:
            if str(proj.get("slug") or "").lower() == lowered:
                match = proj
                break
    if match is None:
        for proj in state["projects"]:
            aliases = {str(a or "").lower() for a in proj.get("legacy_slug_aliases") or ()}
            if lowered in aliases:
                match = proj
                matched_by_alias = True
                break
    if match is None:
        return None, None

    proj = get_project(match["id"], path=path, projects_dir=projects_dir, include_overrides=True)
    if proj is None:
        return None, None
    if want_pack:
        return proj, get_project_pack(proj, want_pack)
    if matched_by_alias:
        packs = proj.get("packs") or []
        for pack in packs:
            legacy = {str(s or "").lower() for s in pack.get("legacy_slugs") or ()}
            if lowered in legacy:
                return proj, pack
        for pack in packs:
            slug = str(pack.get("slug") or "").lower()
            if not slug:
                continue
            if slug == lowered or lowered.endswith(slug) or slug.endswith(lowered):
                return proj, pack
    return proj, get_primary_pack(proj)


def _translate_legacy_lead_seat_write(pack, *, handle=_UNSET, thread=_UNSET, allow_new_seat=False):
    """Fold a legacy lead-seat write into a Pack's registered domain-Alpha seats.

    A Pack that carries registered ``domain_alphas`` keeps ``lead_alpha_handle``
    and ``lead_thread_id`` as exact mirrors of its default seat, so a legacy
    writer (:func:`set_project_lead_seat`, a top-level ``update_project`` patch
    or a Pack-level edit) must be translated instead of writing the mirror
    fields directly — a direct mirror write would be re-derived away on the
    next normalization and the records would drift apart.

    Rules (mutates ``pack`` in place; raises ``ValueError`` on an invalid
    write; nothing is mutated when one is raised):

    * ``handle`` given and non-blank: the seat with that handle becomes the
      default. When no seat carries the handle and ``allow_new_seat`` is set,
      a seat ``{handle, domain: "", label_affinity: [], labels: [],
      thread_id: None, role: "alpha"}`` is appended inheriting the Pack's own
      ``model_stack_id``; otherwise the write is rejected — an unregistered
      handle can never become the default mirror.
    * ``handle`` given and blank: rejected when seats exist — a registered
      Pack always has a default seat, so its lead identity is not clearable
      through this path (clearing a seat's *thread* still works).
    * ``thread`` given: bound to (or cleared from) the target seat — the seat
      ``handle`` selected, else the Pack's current default. A non-blank
      thread already bound to a *different* seat is rejected (no duplicate
      assignments).
    * On success ``default_alpha`` and both mirror fields are rewritten so the
      record is internally consistent before it is persisted.

    Seat fields are registration metadata only: this never grants authority —
    the Tier-3 model-stack authorization path is untouched.

    Returns the default seat's handle (``""`` only when the Pack has neither
    seats nor a lead handle).
    """
    seats = _pack_seats(pack)
    if not seats:
        # Legacy Pack: the lead fields are the source of truth; write them.
        if handle is not _UNSET:
            pack["lead_alpha_handle"] = handle
        if thread is not _UNSET:
            pack["lead_thread_id"] = thread or None
        return str(pack.get("lead_alpha_handle") or "")

    # Defensive: canonicalize seat handles so matching also works when the
    # list still holds raw entries from a same-payload canonical edit.
    for s in seats:
        norm_handle = _normalize_handle(s.get("handle"))
        if norm_handle:
            s["handle"] = norm_handle

    default_handle = _resolve_pack_default_seat_handle(
        pack.get("default_alpha"), pack.get("lead_alpha_handle"), seats
    )
    target_seat = next((s for s in seats if s.get("handle") == default_handle), seats[0])
    pending_seat = None

    if handle is not _UNSET:
        clean_handle = _normalize_handle(handle, strict=True)
        if not clean_handle:
            raise ValueError(
                "cannot clear the lead seat while domain alphas are registered"
            )
        match = next((s for s in seats if s.get("handle") == clean_handle), None)
        if match is None:
            if not allow_new_seat:
                raise ValueError(
                    f"lead_alpha_handle '{clean_handle}' is not a registered domain alpha"
                )
            pending_seat = {
                "handle": clean_handle,
                "domain": "",
                "label_affinity": [],
                "labels": [],
                "thread_id": None,
                "model_stack_id": _normalize_model_stack_id(pack.get("model_stack_id")),
                "role": "alpha",
            }
            target_seat = pending_seat
        else:
            target_seat = match

    if thread is not _UNSET:
        clean_thread = _clean_str(thread or "", 240) or None
        if clean_thread:
            clash = next(
                (
                    s
                    for s in seats
                    if s is not target_seat and str(s.get("thread_id") or "") == clean_thread
                ),
                None,
            )
            if clash is not None:
                raise ValueError(
                    f"thread_id '{clean_thread}' is already bound to domain alpha "
                    f"'{clash.get('handle')}'"
                )
        target_seat["thread_id"] = clean_thread

    if pending_seat is not None:
        seats.append(pending_seat)
        pack["domain_alphas"] = seats
        pack["default_alpha"] = pending_seat["handle"]
        pack["lead_alpha_handle"] = pending_seat["handle"]
        pack["lead_thread_id"] = pending_seat["thread_id"]
        return pending_seat["handle"]

    default_handle = str(target_seat.get("handle") or "")
    pack["default_alpha"] = default_handle
    pack["lead_alpha_handle"] = default_handle
    pack["lead_thread_id"] = target_seat.get("thread_id")
    return default_handle


def set_project_lead_seat(
    project_id,
    *,
    lead_alpha_handle=_UNSET,
    lead_thread_id=_UNSET,
    pack_id=None,
    path=None,
    projects_dir=None,
) -> tuple[dict, dict]:
    """Set or clear a Pack's Lead Alpha Seat and return (project, full_state).

    Without ``pack_id`` the seat is written to the project's primary Pack; the
    top-level mirror fields always follow the primary Pack.
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")

    handle_given = lead_alpha_handle is not _UNSET
    thread_given = lead_thread_id is not _UNSET
    clean_handle = _normalize_handle(lead_alpha_handle, strict=True) if handle_given else _UNSET
    clean_thread = _clean_str(lead_thread_id or "", 240) if thread_given else _UNSET

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        if pack_id and str(pack_id).strip():
            target_pack = get_project_pack(proj, pack_id)
            if target_pack is None:
                raise LookupError(f"Pack not found: {pack_id}")
        else:
            target_pack = get_primary_pack(proj)
        if target_pack is not None:
            if _pack_seats(target_pack):
                # wp-bl9.3: registered domain-Alpha seats — fold the legacy
                # lead write into the canonical default seat so the mirrors
                # and ``default_alpha`` cannot drift apart.
                _translate_legacy_lead_seat_write(
                    target_pack,
                    handle=clean_handle if handle_given else _UNSET,
                    thread=clean_thread if thread_given else _UNSET,
                    allow_new_seat=True,
                )
            else:
                if handle_given:
                    target_pack["lead_alpha_handle"] = clean_handle
                if thread_given:
                    target_pack["lead_thread_id"] = clean_thread or None
        _sync_project_pack_mirrors(proj)
        if thread_given and clean_thread:
            state["thread_projects"][clean_thread] = pid
        # wp-bl9.3: every registered seat thread stays attributed to this
        # Project (the per-Pack ``thread_packs`` mirrors are rebuilt by
        # ``_sync_project_pack_mirrors`` above).
        _map_registered_seat_threads(pid, proj.get("packs") or [], state["thread_projects"])
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)
        return copy.deepcopy(proj), copy.deepcopy(state)


def propose_model_stack(project_id, payload, *, path=None, projects_dir=None) -> tuple[dict, dict]:
    """Record an Alpha's Model Stack proposal (replacing any pending one)."""
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")

    proposed = str(payload.get("proposed_stack_id") or payload.get("model_stack_id") or "").strip()
    if not proposed:
        raise ValueError("proposed_stack_id is required")
    if not _STACK_ID_RE.match(proposed):
        raise ValueError(f"Invalid proposed_stack_id '{proposed}'")
    rationale = _clean_str(payload.get("rationale"), 600)
    if not rationale:
        raise ValueError("rationale is required")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        proposal = {
            "id": "prop_" + uuid.uuid4().hex[:8],
            "proposed_stack_id": proposed,
            "proposed_by_alpha": _normalize_handle(payload.get("proposed_by_alpha"), strict=False) or "",
            "proposed_by_thread_id": _clean_str(payload.get("proposed_by_thread_id") or "", 240),
            "rationale": rationale,
            "est_cost_impact": _clean_str(payload.get("est_cost_impact") or "", 200),
            "status": "pending",
            "created_at": now,
        }
        proj["pending_stack_proposal"] = proposal
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)
        return copy.deepcopy(proj), copy.deepcopy(state)


def resolve_model_stack_proposal(
    project_id, decision, *, note="", path=None, projects_dir=None
) -> tuple[dict, dict, dict]:
    """Approve or dismiss a pending Model Stack proposal; returns (project, resolved, state)."""
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    decision_clean = str(decision or "").strip().lower()
    if decision_clean not in ("approve", "dismiss"):
        raise ValueError("decision must be 'approve' or 'dismiss'")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        proposal = proj.get("pending_stack_proposal")
        if not isinstance(proposal, dict):
            raise ValueError("No pending stack proposal")
        resolved = copy.deepcopy(proposal)
        resolved["status"] = "approved" if decision_clean == "approve" else "dismissed"
        resolved["resolved_at"] = now
        resolved["note"] = _clean_str(note, 400)
        if decision_clean == "approve":
            approved_stack = _normalize_model_stack_id(
                proposal.get("proposed_stack_id"), strict=False
            )
            proj["model_stack_id"] = approved_stack
            primary = get_primary_pack(proj)
            cutover_seats = []
            if primary is not None:
                primary["model_stack_id"] = approved_stack
                # wp-bl9.3: registered seats inherit the approved Pack stack
                # atomically inside this lock, and the resolve response carries a
                # cutover snapshot for the thread-side handoff. Legacy Packs
                # without registered seats keep the previous behaviour (stack
                # metadata only — their lead picks the new stack up at launch).
                seats = _pack_seats(primary)
                if seats:
                    default_handle = _resolve_pack_default_seat_handle(
                        primary.get("default_alpha"), primary.get("lead_alpha_handle"), seats
                    )
                    for seat in seats:
                        seat["model_stack_id"] = approved_stack
                        # wp-bl9.3 (M2): the durable per-seat cutover state is
                        # written in THIS lock, next to the stack switch. A seat
                        # stays ``pending`` until the thread-side handoff durably
                        # completes it, so a partial cutover, an offline seat or
                        # a crashed executor is always retryable — never silently
                        # forgotten. Legacy Packs without seats carry nothing.
                        seat["cutover_state"] = "pending"
                        seat["cutover_stack_id"] = approved_stack
                        seat["cutover_updated_at"] = now
                        cutover_seats.append({
                            "handle": str(seat.get("handle") or ""),
                            "thread_id": str(seat.get("thread_id") or "") or None,
                            "role": str(seat.get("role") or ""),
                            "is_default": str(seat.get("handle") or "") == default_handle,
                            "cutover_state": "pending",
                            "cutover_stack_id": approved_stack,
                        })
            if cutover_seats and primary is not None:
                resolved["cutover"] = {
                    "pack_id": primary.get("id"),
                    "approved_stack_id": approved_stack,
                    "seats": cutover_seats,
                }
            _sync_project_pack_mirrors(proj)
        proj["pending_stack_proposal"] = None
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)
        return copy.deepcopy(proj), copy.deepcopy(resolved), copy.deepcopy(state)


def rebind_domain_alpha_seat_thread(
    project_id, pack_id, handle, new_thread_id, *, path=None, projects_dir=None
) -> tuple[dict, dict]:
    """Rebind a registered domain-Alpha seat to a new thread id; returns (project, state).

    Used by the approved stack cutover (wp-bl9.3): the seat keeps its handle,
    domain and registration and moves onto its takeover thread. When the seat is
    the Pack's default seat the ``lead_thread_id`` mirror follows, and
    :func:`_sync_project_pack_mirrors` / :func:`_map_registered_seat_threads`
    rebuild the project-level mirrors and the ``thread_projects`` /
    ``thread_packs`` attribution. Idempotent: rebinding to the seat's current
    thread is a no-op that still returns the record.
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    ref = str(pack_id or "").strip().lstrip("#").strip()
    if not ref:
        raise ValueError("pack_id is required")
    seat_handle = _normalize_handle(handle, strict=True)
    if not seat_handle:
        raise ValueError("handle is required")
    clean_tid = _clean_str(new_thread_id or "", 240)
    if not clean_tid:
        raise ValueError("new_thread_id is required")

    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        pack = get_project_pack(proj, ref)
        if pack is None:
            raise LookupError(f"Pack not found: {ref}")
        seats = _pack_seats(pack)
        seat = next((s for s in seats if str(s.get("handle") or "") == seat_handle), None)
        if seat is None:
            raise LookupError(f"Domain Alpha seat not found: {seat_handle}")
        if str(seat.get("thread_id") or "").strip() == clean_tid:
            return copy.deepcopy(proj), copy.deepcopy(state)
        # wp-bl9.3 (S1): a seat is never rebound onto a thread that already
        # belongs to another Project or another Pack — the attribution writes
        # below would silently steal the other owner's binding. Checked before
        # anything is mutated, so a rejection leaves the record untouched.
        existing_pid = str((state.get("thread_projects") or {}).get(clean_tid) or "").strip()
        if existing_pid and existing_pid != pid:
            raise ValueError(
                "new_thread_id '%s' is already attributed to another project" % clean_tid
            )
        pack_id_clean = str(pack.get("id") or "").strip()
        for other in state.get("projects") or []:
            if not isinstance(other, dict) or str(other.get("id") or "") == pid:
                continue
            other_tp = other.get("thread_packs") if isinstance(other.get("thread_packs"), dict) else {}
            if str(other_tp.get(clean_tid) or "").strip():
                raise ValueError(
                    "new_thread_id '%s' is already attributed to another Pack" % clean_tid
                )
        local_tp = proj.get("thread_packs") if isinstance(proj.get("thread_packs"), dict) else {}
        local_pack_owner = str(local_tp.get(clean_tid) or "").strip()
        if local_pack_owner and pack_id_clean and local_pack_owner != pack_id_clean:
            raise ValueError(
                "new_thread_id '%s' is already attributed to another Pack" % clean_tid
            )
        seat["thread_id"] = clean_tid
        default_handle = _resolve_pack_default_seat_handle(
            pack.get("default_alpha"), pack.get("lead_alpha_handle"), seats
        )
        if seat_handle == default_handle:
            pack["lead_thread_id"] = clean_tid
        _sync_project_pack_mirrors(proj)
        state["thread_projects"][clean_tid] = pid
        # wp-bl9.3: every registered seat thread stays attributed to this
        # Project and its Pack (the per-Pack mirrors are rebuilt above).
        _map_registered_seat_threads(pid, proj.get("packs") or [], state["thread_projects"])
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)
        return copy.deepcopy(proj), copy.deepcopy(state)


def set_seat_cutover_state(
    project_id, pack_id, handle, cutover_state, *, stack_id=None, path=None, projects_dir=None
) -> tuple[dict, dict]:
    """Persist one registered seat's durable stack-cutover state (wp-bl9.3 M2).

    The cutover executor calls this after every per-seat outcome so a partial
    cutover survives a crash: ``handed_off`` once a seat is on (or already
    running on) the approved stack, ``failed`` for a seat whose takeover could
    not spawn — the target stack is kept so a retry re-attempts exactly that
    seat — while a seat that was unreachable stays ``pending``. Returns
    ``(project, state)`` copies; raises ``LookupError`` for an unknown project,
    Pack or seat and ``ValueError`` for a bad handle or state.
    """
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    ref = str(pack_id or "").strip().lstrip("#").strip()
    if not ref:
        raise ValueError("pack_id is required")
    seat_handle = _normalize_handle(handle, strict=True)
    if not seat_handle:
        raise ValueError("handle is required")
    clean_state = str(cutover_state or "").strip().lower()
    if clean_state not in SEAT_CUTOVER_STATES:
        raise ValueError(
            "cutover_state must be one of: %s" % ", ".join(SEAT_CUTOVER_STATES)
        )
    target = _resolve_path(path)
    pdir = _resolve_projects_dir(projects_dir, target)
    now = _now_iso()
    with _PROJECTS_LOCK:
        state = _load_unlocked(target, pdir)
        proj = next((p for p in state["projects"] if p["id"] == pid), None)
        if proj is None:
            raise LookupError(f"Project not found: {pid}")
        pack = get_project_pack(proj, ref)
        if pack is None:
            raise LookupError(f"Pack not found: {ref}")
        seats = _pack_seats(pack)
        seat = next((s for s in seats if str(s.get("handle") or "") == seat_handle), None)
        if seat is None:
            raise LookupError(f"Domain Alpha seat not found: {seat_handle}")
        clean_stack = _clean_str(stack_id or "", 80)
        if not clean_stack:
            # Keep the stack the seat already tracks: the approved target when a
            # retry is still owed, the seat's own stack otherwise.
            clean_stack = _clean_str(seat.get("cutover_stack_id") or "", 80) or _clean_str(
                seat.get("model_stack_id") or "", 80
            )
        seat["cutover_state"] = clean_state
        if clean_stack:
            seat["cutover_stack_id"] = clean_stack
        seat["cutover_updated_at"] = now
        proj["updated_at"] = now
        _persist(target, pdir, proj, state)
        return copy.deepcopy(proj), copy.deepcopy(state)


def _count_unread_inbox(pdir: pathlib.Path, pid: str) -> int:
    """Unread bridge memos for one project, delegating to :mod:`bridge` when importable."""
    try:
        import bridge as _bridge

        return _bridge.unread_inbox_count(pid, projects_dir=pdir)
    except ImportError:
        pass
    target = pathlib.Path(pdir) / pid / "inbox.json"
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return 0
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict) and isinstance(raw.get("messages"), list):
        items = raw["messages"]
    else:
        return 0
    return sum(
        1
        for item in items
        if isinstance(item, dict) and str(item.get("status") or "").strip().lower() == "unread"
    )


def _count_fence_warnings(pdir: pathlib.Path, pid: str) -> int:
    target = pathlib.Path(pdir) / pid / "fence-events.jsonl"
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return 0
    count = 0
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            event = json.loads(text)
        except ValueError:
            continue
        if isinstance(event, dict) and not event.get("acked"):
            count += 1
    return count


def _fence_events_path(pdir, pid) -> pathlib.Path:
    return pathlib.Path(pdir) / pid / "fence-events.jsonl"


def append_fence_event(project_id, event, *, path=None, projects_dir=None) -> dict:
    """Append one fence audit event to ``<pdir>/<pid>/fence-events.jsonl`` (UTF-8 LF)."""
    pid = _clean_project_id(project_id)
    if not pid:
        raise ValueError("Invalid project id")
    if not isinstance(event, dict):
        event = {}
    normalized = {
        "id": "fev_" + uuid.uuid4().hex[:10],
        "ts": _clean_str(event.get("ts") or _now_iso(), 48),
        "thread_id": _clean_str(event.get("thread_id") or "", 240),
        "tool": _clean_str(event.get("tool") or "", 64),
        "target_path": _clean_str(event.get("target_path") or "", 500),
        "kind": _clean_str(event.get("kind") or "read_outside_fence", 64),
        "mode": _clean_str(event.get("mode") or "write_fenced", 32),
        "detail": _clean_str(event.get("detail") or "", 400),
        "acked": bool(event.get("acked", False)),
    }
    pdir = _resolve_projects_dir(projects_dir, _resolve_path(path))
    target = _fence_events_path(pdir, pid)
    with _PROJECTS_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(normalized, ensure_ascii=False) + "\n")
    return normalized


def _read_fence_events_unlocked(target: pathlib.Path) -> list:
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    events = []
    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            parsed = json.loads(text)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def list_fence_events(project_id, *, limit=50, unacked_only=False, path=None, projects_dir=None) -> dict:
    """List a project's fence events newest-first with an unacked warning count."""
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    pdir = _resolve_projects_dir(projects_dir, _resolve_path(path))
    target = _fence_events_path(pdir, pid)
    with _PROJECTS_LOCK:
        state = load_projects_state(path=path, projects_dir=pdir)
        if not any(p["id"] == pid for p in state["projects"]):
            raise LookupError(f"Project not found: {pid}")
        events = _read_fence_events_unlocked(target)
    unacked_count = sum(1 for e in events if not e.get("acked"))
    total = len(events)
    if unacked_only:
        events = [e for e in events if not e.get("acked")]
    limit = _coerce_int(limit, 50, 1, 500)
    return {
        "project_id": pid,
        "events": list(reversed(events))[:limit],
        "unacked_count": unacked_count,
        "total": total,
    }


def ack_fence_events(project_id, *, event_ids=None, path=None, projects_dir=None) -> dict:
    """Ack fence events (all unacked, or the given ids) and rewrite the log atomically."""
    pid = _clean_project_id(project_id)
    if not pid:
        raise LookupError("Project not found")
    pdir = _resolve_projects_dir(projects_dir, _resolve_path(path))
    target = _fence_events_path(pdir, pid)
    wanted = None
    if event_ids is not None:
        wanted = {str(e).strip() for e in (event_ids if isinstance(event_ids, (list, tuple, set)) else [event_ids]) if str(e).strip()}
    now = _now_iso()
    acked_count = 0
    with _PROJECTS_LOCK:
        state = load_projects_state(path=path, projects_dir=pdir)
        if not any(p["id"] == pid for p in state["projects"]):
            raise LookupError(f"Project not found: {pid}")
        events = _read_fence_events_unlocked(target)
        updated = []
        for event in events:
            if event.get("acked"):
                updated.append(event)
                continue
            if wanted is not None and str(event.get("id") or "") not in wanted:
                updated.append(event)
                continue
            event["acked"] = True
            event["acked_at"] = now
            acked_count += 1
            updated.append(event)
        if acked_count:
            _atomic_write_jsonl(target, updated)
    remaining = sum(1 for e in updated if not e.get("acked"))
    return {"ok": True, "project_id": pid, "acked_count": acked_count, "fence_warning_count": remaining}


def _atomic_write_jsonl(target: pathlib.Path, events: list) -> None:
    """Atomically rewrite a JSONL file (temp file + os.replace, UTF-8 LF)."""
    target = pathlib.Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", dir=str(target.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for event in events:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def list_projects_directory(state=None, *, path=None, projects_dir=None) -> list:
    """Lightweight cross-project directory for Alphas (no threads, Pups or spend)."""
    if isinstance(state, dict):
        st = _normalize_state(copy.deepcopy(state))
    else:
        st = load_projects_state(path=path, projects_dir=projects_dir)
    out = []
    for proj in st["projects"]:
        effective, _applied = apply_in_repo_overrides(proj)
        out.append(
            {
                "id": proj.get("id") or "",
                "slug": proj.get("slug") or "",
                "name": proj.get("name") or "",
                "status": proj.get("status") or "active",
                "lead_alpha_handle": proj.get("lead_alpha_handle"),
                "model_stack_id": proj.get("model_stack_id") or get_default_model_stack_id(),
                "description": effective.get("description") or "",
            }
        )
    return out


def _strip_inline_comment(value: str) -> str:
    quote = ""
    for i, ch in enumerate(value):
        if quote:
            if ch == quote:
                quote = ""
            continue
        if ch in ("'", '"'):
            quote = ch
            continue
        if ch == "#" and (i == 0 or value[i - 1].isspace()):
            return value[:i].rstrip()
    return value


def _parse_scalar(value: str):
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    lowered = text.lower()
    if lowered in ("true", "yes", "on"):
        return True
    if lowered in ("false", "no", "off"):
        return False
    if lowered in ("null", "~", "none"):
        return None
    if re.fullmatch(r"-?\d+", text):
        try:
            return int(text)
        except ValueError:
            return text
    return text


def _parse_simple_yaml(text: str) -> dict:
    """Parse a flat ``key: value`` YAML document with no external dependencies.

    Blank lines, ``#`` comments, quoted scalars and nested blocks are handled;
    anything that is not a flat top-level scalar mapping is skipped.
    """
    result = {}
    if not isinstance(text, str):
        return result
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            continue
        if line[:1] in (" ", "\t") or stripped.startswith("- "):
            continue  # nested block / list content: never a top-level override field
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        if not key or not re.fullmatch(r"[A-Za-z0-9_.-]+", key):
            continue
        value = _strip_inline_comment(rest).strip()
        if not value:
            continue  # a nested mapping starts here; nothing to store
        result[key] = _parse_scalar(value)
    return result


def load_in_repo_overrides(root_cwd: str) -> dict:
    """Read the safe, team-shareable override fields from ``<root_cwd>/.wolfepack/``."""
    text = str(root_cwd or "").strip()
    if not text:
        return {}
    try:
        root = pathlib.Path(text).expanduser()
        if not root.is_dir():
            return {}
    except (OSError, RuntimeError, ValueError):
        return {}

    base = root / ".wolfepack"
    data = {}
    json_path = base / "project.json"
    yaml_path = base / "project.yaml"
    try:
        if json_path.is_file():
            try:
                parsed = json.loads(json_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                return {}
            data = parsed if isinstance(parsed, dict) else {}
        elif yaml_path.is_file():
            try:
                raw_yaml = yaml_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                return {}
            parsed = _parse_simple_yaml(raw_yaml)
            data = parsed if isinstance(parsed, dict) else {}
    except OSError:
        return {}

    overrides = {}
    for key in SAFE_IN_REPO_OVERRIDE_FIELDS:
        if key not in data:
            continue
        val = data.get(key)
        if val is None or isinstance(val, (dict, list, tuple)):
            continue
        clean = " ".join(str(val).split())[: _OVERRIDE_LIMITS[key]]
        if clean:
            overrides[key] = clean
    return overrides


def apply_in_repo_overrides(project: dict) -> tuple[dict, dict]:
    """Return ``(effective_copy, applied_overrides)`` without mutating the stored project."""
    effective = copy.deepcopy(project) if isinstance(project, dict) else {}
    applied = {}
    if not effective:
        return effective, applied
    overrides = load_in_repo_overrides(effective.get("root_cwd") or effective.get("cwd") or "")
    for key, value in overrides.items():
        if key not in SAFE_IN_REPO_OVERRIDE_FIELDS or not value:
            continue
        effective[key] = value
        applied[key] = value
    return effective, applied


def enrich_projects(
    state,
    sessions=None,
    *,
    alphas=None,
    projects_dir=None,
    pack_quotas=None,
    spend_guard=None,
    profiles_by_id=None,
    archived_ids=None,
) -> list:
    """Return projects enriched with live spend, thread counts, seats, quotas, failover status and bridge badges.

    wp-4y0.47: ``thread_count`` / ``thread_ids`` (project- and pack-level)
    exclude archived sessions — the row ``archived`` flag OR membership of the
    session id (or any alias) in the persisted ``archived_ids`` list the server
    passes in. Spend, running counts and ``last_activity_at`` still reflect
    every assigned thread, so no history is hidden from the money view.
    """
    st = _normalize_state(state)
    tp = st["thread_projects"]
    sess_list = list(sessions or [])
    by_proj = {p["id"]: [] for p in st["projects"]}
    for sess in sess_list:
        if not isinstance(sess, dict):
            continue
        sid = str(sess.get("id") or "")
        pid = tp.get(sid)
        if not pid:
            for aid in sess.get("alias_ids") or ():
                cand = tp.get(str(aid))
                if cand:
                    pid = cand
                    break
        if pid in by_proj:
            by_proj[pid].append(sess)

    if alphas is None:
        try:
            import council as _council

            alphas = _council.list_alphas()
        except Exception:
            alphas = []
    alpha_list = alphas if isinstance(alphas, (list, tuple)) else []
    alpha_by_handle = {}
    for alpha in alpha_list:
        if isinstance(alpha, dict):
            handle = str(alpha.get("handle") or "").strip().lower()
            if handle:
                alpha_by_handle[handle] = alpha

    pdir = _resolve_projects_dir(projects_dir)

    # wp-4y0.47: reconcile the persisted ``archived_ids`` list with the row-level
    # flag (same tri-check the server uses in its session list), so thread
    # counts never inflate with archived threads.
    aid_set = {str(a).strip() for a in (archived_ids or ()) if str(a or "").strip()}

    def _is_archived_session(sess):
        if sess.get("archived"):
            return True
        sid = str(sess.get("id") or "").strip()
        if sid and sid in aid_set:
            return True
        return any(str(aid).strip() in aid_set for aid in (sess.get("alias_ids") or ()) if str(aid or "").strip())

    enriched = []
    for proj in st["projects"]:
        pid = proj["id"]
        assigned = by_proj.get(pid, [])
        assigned.sort(
            key=lambda s: str(s.get("updated_at") or s.get("started_at") or ""),
            reverse=True,
        )
        active_assigned = [s for s in assigned if not _is_archived_session(s)]
        total_spend = 0.0
        api_spend = 0.0
        running_count = 0
        latest_ts = str(proj.get("updated_at") or proj.get("created_at") or "")
        for s in assigned:
            stats = s.get("stats") or {}
            cost = float(stats.get("est_cost_usd") or 0.0)
            total_spend += cost
            if not stats.get("is_subscription") and not stats.get("is_local"):
                api_spend += cost
            if s.get("status") == "running":
                running_count += 1
            s_ts = str(s.get("updated_at") or s.get("started_at") or "")
            if s_ts > latest_ts:
                latest_ts = s_ts

        effective, applied = apply_in_repo_overrides(proj)
        item = copy.deepcopy(effective)
        handle = str(proj.get("lead_alpha_handle") or "").strip().lower()
        item["lead_alpha"] = copy.deepcopy(alpha_by_handle.get(handle)) if handle else None
        item["model_stack_id"] = proj.get("model_stack_id") or get_default_model_stack_id()
        item["isolation_mode"] = proj.get("isolation_mode") or "write_fenced"
        item["pending_stack_proposal"] = copy.deepcopy(proj.get("pending_stack_proposal"))
        item["unread_inbox_count"] = _count_unread_inbox(pdir, pid)
        item["fence_warning_count"] = _count_fence_warnings(pdir, pid)
        item["effective_overrides"] = applied
        item["thread_count"] = len(active_assigned)
        item["running_count"] = running_count
        item["spend_usd"] = round(total_spend, 2)
        item["api_spend_usd"] = round(api_spend, 2)
        item["last_activity_at"] = latest_ts
        item["thread_ids"] = [str(s.get("id") or "") for s in active_assigned if s.get("id")]

        # v3: attribute each assigned session to its Pack via ``thread_packs``;
        # sessions whose thread is not mapped to a Pack count toward the primary.
        thread_packs = proj.get("thread_packs") if isinstance(proj.get("thread_packs"), dict) else {}
        packs_list = proj.get("packs") or []
        primary_pack_id = proj.get("primary_pack_id")
        pack_id_set = {p.get("id") for p in packs_list}
        if primary_pack_id not in pack_id_set and packs_list:
            primary_pack_id = packs_list[0].get("id")
        by_pack = {p.get("id"): [] for p in packs_list}
        for s in assigned:
            pack_id = thread_packs.get(str(s.get("id") or ""))
            if not pack_id:
                for aid in s.get("alias_ids") or ():
                    pack_id = thread_packs.get(str(aid))
                    if pack_id:
                        break
            if pack_id not in by_pack:
                pack_id = primary_pack_id
            if pack_id in by_pack:
                by_pack[pack_id].append(s)
        for pack in item.get("packs") or []:
            pack_sessions = by_pack.get(pack.get("id"), [])
            pack_spend = 0.0
            pack_api_spend = 0.0
            pack_running = 0
            for s in pack_sessions:
                stats = s.get("stats") or {}
                cost = float(stats.get("est_cost_usd") or 0.0)
                pack_spend += cost
                if not stats.get("is_subscription") and not stats.get("is_local"):
                    pack_api_spend += cost
                if s.get("status") == "running":
                    pack_running += 1
            pack_lead = str(pack.get("lead_alpha_handle") or "").strip().lower()
            pack["lead_alpha"] = copy.deepcopy(alpha_by_handle.get(pack_lead)) if pack_lead else None
            # wp-4y0.47: thread counts exclude archived sessions (spend/running
            # above still cover every assigned thread).
            active_pack_sessions = [s for s in pack_sessions if not _is_archived_session(s)]
            pack["thread_count"] = len(active_pack_sessions)
            pack["running_count"] = pack_running
            pack["spend_usd"] = round(pack_spend, 2)
            pack["api_spend_usd"] = round(pack_api_spend, 2)
            pack["thread_ids"] = [str(s.get("id") or "") for s in active_pack_sessions if s.get("id")]
            pack["worktree_prefix"] = f"{pack.get('slug') or 'pack'}-"

        fo_eval = evaluate_project_failover(
            item,
            pack_quotas=pack_quotas,
            spend_guard=spend_guard,
            profiles_by_id=profiles_by_id,
            # wp-4y0.47: the UI's one-click banner posts ``next_pack_id`` back
            # as an explicit target — never offer a seatless Pack as that
            # candidate (it can then never be auto-promoted, wp-4y0.41).
            require_pack_lead=True,
        )
        per_pack_quotas = fo_eval.get("pack_quotas") or {}
        for pack in item.get("packs") or []:
            pack["quota"] = copy.deepcopy(per_pack_quotas.get(pack.get("id")))
        item["failover_status"] = {k: v for k, v in fo_eval.items() if k != "pack_quotas"}
        try:
            recent_evts = _read_fence_events_unlocked(_pack_events_path(pdir, pid))
        except Exception:
            recent_evts = []
        item["recent_failover_events"] = list(reversed(recent_evts))[:5]
        enriched.append(item)

    enriched.sort(key=lambda p: (str(p.get("last_activity_at") or ""), str(p.get("created_at") or "")), reverse=True)
    return enriched


def infer_project_id_for_cwd(cwd, *, projects_dir=None) -> str:
    """wp-4y0.24: return the id of the registered project whose root best contains ``cwd``.

    Scans non-archived projects and matches via component-wise containment
    (``os.path.commonpath``), never a string prefix, so a sibling directory
    whose name merely starts with the project root's name does NOT match.
    When several roots contain ``cwd`` (overlapping/stacked worktrees) the
    DEEPEST root wins. Returns ``""`` (fail closed) for an empty/invalid
    ``cwd`` or when nothing matches.
    """
    cwd_raw = str(cwd or "").strip()
    if not cwd_raw:
        return ""
    try:
        cwd_norm = os.path.normcase(os.path.realpath(cwd_raw))
    except (OSError, ValueError):
        return ""
    if not cwd_norm:
        return ""
    try:
        state = load_projects_state(projects_dir=projects_dir)
    except Exception:
        return ""
    best_pid = ""
    best_depth = -1
    for proj in state.get("projects") or []:
        if not isinstance(proj, dict):
            continue
        if str(proj.get("status") or "active").strip().lower() == "archived":
            continue
        pid = str(proj.get("id") or "").strip()
        if not pid:
            continue
        root_raw = str(proj.get("root_cwd") or proj.get("cwd") or "").strip()
        if not root_raw:
            continue
        try:
            root_norm = os.path.normcase(os.path.realpath(root_raw))
        except (OSError, ValueError):
            continue
        if not root_norm:
            continue
        try:
            common = os.path.commonpath([cwd_norm, root_norm])
        except ValueError:
            # Different Windows drives (or mixed abs/rel): never a match.
            continue
        if common != root_norm:
            continue
        depth = root_norm.count(os.sep) + root_norm.count("/")
        if best_depth < depth:
            best_pid = pid
            best_depth = depth
    return best_pid


__all__ = [
    "AUTO_FAILOVER_TRIGGERS",
    "DEFAULT_BRIDGE_POLICY",
    "DEFAULT_MODEL_STACK_ID",
    "DEFAULT_PACK_POLICY",
    "DEFAULT_PERMISSION_DELEGATION",
    "DEFAULT_PROJECT_COLORS",
    "DEN_LEAD_PATH",
    "DEN_LEAD_SCHEMA_VERSION",
    "MAX_DOMAIN_ALPHAS_PER_PACK",
    "PackDeleteBlockedError",
    "PROJECTS_DIR",
    "PROJECTS_PATH",
    "PROJECT_SCHEMA_VERSION",
    "PROTECTED_PROJECT_FIELDS",
    "RESERVED_PROJECT_SLUGS",
    "SAFE_IN_REPO_OVERRIDE_FIELDS",
    "VALID_DIRECT_WAKE_POLICIES",
    "VALID_DOMAIN_ALPHA_ROLES",
    "VALID_EXTRA_DIR_MODES",
    "VALID_ISOLATION_MODES",
    "VALID_PACK_MODES",
    "VALID_PACK_PLATFORMS",
    "VALID_PACK_ROUTING",
    "VALID_PACK_STATES",
    "VALID_PERMISSION_DELEGATION_MODES",
    "VALID_PERMISSION_PRESETS",
    "VALID_PROJECT_ORIGINS",
    "VALID_PROJECT_STATUSES",
    "ack_fence_events",
    "add_project_pack",
    "append_fence_event",
    "apply_in_repo_overrides",
    "assign_thread_project",
    "cascade_alpha_handle_rename",
    "create_project",
    "default_den_lead",
    "delete_project",
    "delete_project_pack",
    "detect_project_presets",
    "enrich_projects",
    "evaluate_project_failback",
    "evaluate_project_failover",
    "failover_project_pack",
    "get_default_model_stack_id",
    "get_primary_pack",
    "get_project",
    "get_project_pack",
    "infer_pack_platform",
    "infer_project_id_for_cwd",
    "is_temp_or_test_cwd",
    "list_fence_events",
    "list_pack_domain_alphas",
    "list_pack_events",
    "list_project_domain_alphas",
    "list_projects_directory",
    "load_den_lead",
    "load_in_repo_overrides",
    "load_projects_state",
    "maybe_auto_failback_project",
    "maybe_auto_failover_project",
    "merge_projects",
    "pack_worktree_name",
    "propose_model_stack",
    "recover_exhausted_packs",
    "reorder_project_packs",
    "resolve_default_domain_alpha",
    "resolve_model_stack_proposal",
    "resolve_pack_default_domain_alpha",
    "resolve_project_and_pack",
    "select_pack_for_bead",
    "set_project_lead_seat",
    "set_seat_cutover_state",
    "update_den_lead",
    "update_project",
    "update_project_pack",
]
