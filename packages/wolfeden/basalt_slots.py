#!/usr/bin/env python3
"""Shared local-Basalt slot manager (wp-4yc.1).

The one place the local-Basalt Pup concurrency cap lives, so that ``howl`` (Go),
``packrun.ps1`` (PowerShell) and WolfeDen's ``server.py`` all agree on the same
on-disk protocol:

- **Slot locks** — ``<runs_dir>/.local-basalt-slots/slot-<1..cap>.lock``, each an
  atomically created (``O_CREAT | O_EXCL``) JSON document::

      {"slot": 1, "pid": 12345, "run_id": "20261220-070000-abcdef",
       "model": "local-basalt", "acquired_at": "2026-12-20T07:00:00.000Z"}

  Because creation is exclusive, two processes racing for slot 3 can never both
  win: the loser sees ``FileExistsError`` and moves to the next free slot.
- **Stale reaping** — a lock whose ``pid`` is dead (or ``<= 0``) is removed
  before acquisition, so a killed Pup never wedges the fleet.
- **Write grace** — an empty or unparseable lock younger than
  :data:`SLOT_WRITE_GRACE_S` is a contender caught between ``open`` and ``write``,
  so it counts as active instead of being reaped.
- **Legacy safeguard** — a ``<runs_dir>/*.meta.json`` still ``running`` on a
  Basalt model with a live PID and no matching slot lock also counts, so Pups
  started before this protocol existed are not oversubscribed.
- **Cap configuration** — one 5-layer precedence chain (default ``4``, clamped
  ``1..12``) shared by every runner, ending in the environment variables
  ``WOLFE_LOCAL_BASALT_MAX_CONCURRENT`` / ``LOCAL_BASALT_MAX_CONCURRENT_PUPS``.

Where the cap is exceeded, callers spill the Pup over to an OpenRouter model
(default ``qwen4``, then the ``qwen4 -> deepseek -> glm`` chain) and record the
spillover in ``meta.json`` with :func:`spillover_meta_fields`.

Why 4: more than four local Pups share the RTX 5090 Slot 2 KV cache and each
extra one degrades all of them (KV thrash).

Stdlib-only; never reads ``.env`` or credential files, never spawns a
subprocess (a dead-PID probe is an in-process Win32/``os.kill`` call), and never
writes outside ``<runs_dir>/.local-basalt-slots/``.
"""
from __future__ import annotations

import ctypes
import datetime
import json
import os
import pathlib
import re
import threading
import time
from typing import Any, Callable, Mapping

__all__ = [
    "DEFAULT_LOCAL_BASALT_MAX_CONCURRENT",
    "MAX_LOCAL_BASALT_CONCURRENT",
    "DEFAULT_SPILLOVER_MODEL",
    "DEFAULT_SPILLOVER_CHAIN",
    "SLOTS_DIRNAME",
    "SLOT_WRITE_GRACE_S",
    "SPILLOVER_REASON_CAP_REACHED",
    "BasaltSlotLease",
    "acquire_slot",
    "default_repo_root",
    "default_fleet_policy_path",
    "effective_spillover_chain",
    "inspect_active_slots",
    "is_basalt_model",
    "is_pid_alive",
    "read_local_basalt_cap_config",
    "spillover_meta_fields",
]

# --- constants -----------------------------------------------------------------

#: Concurrent local-Basalt Pups allowed by default (the RTX 5090 Slot 2 safe cap).
DEFAULT_LOCAL_BASALT_MAX_CONCURRENT = 4
#: Hard ceiling; anything higher is clamped down to this.
MAX_LOCAL_BASALT_CONCURRENT = 12
#: OpenRouter model a capped local Pup spills over to.
DEFAULT_SPILLOVER_MODEL = "qwen4"
#: Fallback order after :data:`DEFAULT_SPILLOVER_MODEL` when that route is down.
DEFAULT_SPILLOVER_CHAIN = ("qwen4", "deepseek", "glm")
#: Sub-directory of ``runs/`` holding the slot lock files.
SLOTS_DIRNAME = ".local-basalt-slots"
#: A lock younger than this that is empty/unparseable is mid-write, not stale.
SLOT_WRITE_GRACE_S = 2.0
#: ``meta.json`` value of ``spillover_reason`` when the cap forced the spill.
SPILLOVER_REASON_CAP_REACHED = "local_basalt_cap_reached"

#: Exclusive-create retries when every free slot name is lost to a race.
_ACQUIRE_MAX_ATTEMPTS = 6
#: Pause between those retries, seconds.
_ACQUIRE_RETRY_SLEEP_S = 0.01

_SLOT_LOCK_GLOB = "slot-*.lock"
_META_GLOB = "*.meta.json"
#: Top-level YAML keys accepted from a hand-edited ``wolfepack.config.yaml``.
_FLAT_KEY_RE = re.compile(r"[A-Za-z0-9_.-]+")

#: Exact Basalt model spellings, compared case-insensitively.
_BASALT_MODEL_NAMES = ("local-basalt", "qwen4-35b-a3b-nvfp4")
#: Basalt model prefixes (the alias map resolves local-basalt to ``basalt/...``).
_BASALT_MODEL_PREFIXES = ("basalt/",)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5

#: Serializes release() across threads (acquisition uses the filesystem itself).
_RELEASE_LOCK = threading.RLock()


# --- small helpers -------------------------------------------------------------


def is_basalt_model(model: Any) -> bool:
    """True for an explicit or resolved local-Basalt model string.

    Matches ``local-basalt``, anything starting with ``basalt/`` and the bare
    NVFP4 quant name ``qwen4-35b-a3b-nvfp4``, ignoring case and padding.
    """
    if not isinstance(model, str):
        return False
    text = model.strip().lower()
    if not text:
        return False
    return text in _BASALT_MODEL_NAMES or text.startswith(_BASALT_MODEL_PREFIXES)


def is_pid_alive(pid: Any) -> bool:
    """True while the process for ``pid`` still runs; never spawns a subprocess.

    Windows uses ``OpenProcess`` + ``GetExitCodeProcess == STILL_ACTIVE``; a
    denied handle means the process exists under another account, so it counts
    as alive. Unix uses the ``os.kill(pid, 0)`` probe.
    """
    try:
        pid_value = int(pid)
    except (TypeError, ValueError):
        return False
    if isinstance(pid, bool) or pid_value <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid_value, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        open_process = kernel32.OpenProcess
        open_process.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        open_process.restype = ctypes.c_void_p
        get_exit_code = kernel32.GetExitCodeProcess
        get_exit_code.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        get_exit_code.restype = ctypes.c_int
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int
    except (AttributeError, OSError):
        return False
    handle = open_process(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid_value)
    if not handle:
        return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
    try:
        code = ctypes.c_uint32()
        if not get_exit_code(handle, ctypes.byref(code)):
            return False
        return code.value == _STILL_ACTIVE
    finally:
        close_handle(handle)


def _utc_now_iso_ms() -> str:
    """UTC timestamp with millisecond precision, e.g. ``2026-12-20T07:00:00.000Z``."""
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _claude_home_dir(claude_home: Any = None) -> pathlib.Path:
    if claude_home is not None:
        return pathlib.Path(claude_home)
    return pathlib.Path.home() / ".claude"


def default_repo_root() -> pathlib.Path:
    """The wolfepack repo root this module ships inside (``<repo>/packages/wolfeden``)."""
    return pathlib.Path(__file__).resolve().parents[2]


def default_fleet_policy_path(
    claude_home: Any = None, env: Mapping[str, str] | None = None
) -> pathlib.Path:
    """Fleet policy path: ``$WOLFEPACK_FLEET_POLICY_FILE``, else ``~/.claude/...``."""
    environ = os.environ if env is None else env
    raw = str(environ.get("WOLFEPACK_FLEET_POLICY_FILE", "") or "").strip()
    if raw:
        return pathlib.Path(raw)
    return _claude_home_dir(claude_home) / "wolfeden-fleet-policy.json"


def _clamp_cap(value: Any) -> int:
    """Coerce ``value`` to the cap range, falling back to the default."""
    num = _coerce_cap(value)
    if num is None:
        num = DEFAULT_LOCAL_BASALT_MAX_CONCURRENT
    return max(1, min(MAX_LOCAL_BASALT_CONCURRENT, num))


def _coerce_cap(value: Any) -> int | None:
    """Best-effort positive int for a cap setting; ``None`` when non-positive or invalid."""
    if value is None or isinstance(value, bool):
        return None
    num: int | None = None
    if isinstance(value, int):
        num = value
    elif isinstance(value, float):
        num = int(value) if value.is_integer() else None
    elif isinstance(value, str):
        text = value.strip().strip("'\"")
        if not text:
            return None
        try:
            num = int(text)
        except ValueError:
            return None
    if num is None or num <= 0:
        return None
    return num


def _coerce_bool(value: Any) -> bool | None:
    """Best-effort bool for a TOML/YAML/JSON scalar; ``None`` when unreadable."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "yes", "on", "1"):
            return True
        if text in ("false", "no", "off", "0"):
            return False
    return None


def _coerce_model(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _coerce_chain(value: Any) -> list[str] | None:
    """Deduplicated list of non-empty model ids, or ``None`` when unusable."""
    if not isinstance(value, (list, tuple)):
        return None
    out: list[str] = []
    for item in value:
        token = _coerce_model(item)
        if token and token not in out:
            out.append(token)
    return out or None


def _strip_inline_comment(text: str) -> str:
    stripped = text.strip()
    if stripped[:1] in ("'", '"'):
        end = stripped.find(stripped[0], 1)
        if end > 0:
            return stripped[: end + 1]
    idx = text.find("#")
    return text if idx < 0 else text[:idx]


def _parse_flat_yaml(text: str) -> dict[str, str]:
    """Parse a flat top-level ``key: value`` YAML document, stdlib-only.

    Comments, blank lines, quoted scalars and document markers are handled;
    nested blocks and list items are skipped (never a top-level setting).
    """
    result: dict[str, str] = {}
    if not isinstance(text, str):
        return result
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            continue
        if line[:1] in (" ", "\t") or stripped.startswith("- "):
            continue
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        key = key.strip()
        if not key or not _FLAT_KEY_RE.match(key):
            continue
        value = _strip_inline_comment(rest).strip()
        if not value:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1].strip()
        result.setdefault(key, value)
    return result


def _read_json_dict(path: pathlib.Path) -> dict[str, Any]:
    """Read a JSON object; any missing/corrupt/non-object file yields ``{}``."""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_flat_yaml(path: pathlib.Path) -> dict[str, str]:
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            return _parse_flat_yaml(fh.read())
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


# --- cap configuration ---------------------------------------------------------


def read_local_basalt_cap_config(
    *,
    claude_home: Any = None,
    repo_root: Any = None,
    wolfeden_cfg: Mapping[str, Any] | None = None,
    fleet_policy_cfg: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve the local-Basalt cap settings, lowest precedence first.

    1. Defaults: ``4`` concurrent, OpenRouter spillover on to ``qwen4`` via the
       ``qwen4 -> deepseek -> glm`` chain (``source`` ``"default"``).
    2. ``wolfepack.config.yaml`` — ``~/.claude/`` first, then ``<repo_root>/`` so
       the project's file wins (``LOCAL_BASALT_MAX_CONCURRENT_PUPS`` /
       ``max_local_basalt_pups``).
    3. ``~/.claude/wolfeden.json`` (``local_basalt_max_concurrent_pups`` /
       ``max_local_basalt_pups`` / ``basalt_pup_cap``).
    4. The fleet policy file (``$WOLFEPACK_FLEET_POLICY_FILE`` or
       ``~/.claude/wolfeden-fleet-policy.json``), which also carries
       ``allow_openrouter_spillover``, ``spillover_model`` and
       ``spillover_chain``.
    5. ``WOLFE_LOCAL_BASALT_MAX_CONCURRENT``, then
       ``LOCAL_BASALT_MAX_CONCURRENT_PUPS``.

    ``source`` names the layer that supplied the effective ``max_concurrent``.
    The injected ``*_cfg`` mappings (and ``env``/``claude_home``/``repo_root``)
    keep this hermetic for tests; ``None`` means "read it from disk".
    """
    environ: Mapping[str, str] = os.environ if env is None else env
    home = _claude_home_dir(claude_home)
    repo = pathlib.Path(repo_root) if repo_root is not None else default_repo_root()

    cfg: dict[str, Any] = {
        "max_concurrent": DEFAULT_LOCAL_BASALT_MAX_CONCURRENT,
        "allow_openrouter_spillover": True,
        "spillover_model": DEFAULT_SPILLOVER_MODEL,
        "spillover_chain": list(DEFAULT_SPILLOVER_CHAIN),
        "source": "default",
    }

    # 2. wolfepack.config.yaml: the user's file, then the project's (which wins).
    for yaml_path in (home / "wolfepack.config.yaml", repo / "wolfepack.config.yaml"):
        fields = _read_flat_yaml(yaml_path)
        if not fields:
            continue
        lowered = {str(key).strip().lower(): value for key, value in fields.items()}
        for key in ("local_basalt_max_concurrent_pups", "max_local_basalt_pups"):
            if key not in lowered:
                continue
            cap = _coerce_cap(lowered[key])
            if cap is not None:
                cfg["max_concurrent"] = _clamp_cap(cap)
                cfg["source"] = "wolfepack.config.yaml"
                break

    # 3. ~/.claude/wolfeden.json
    wolfeden = (
        wolfeden_cfg if wolfeden_cfg is not None else _read_json_dict(home / "wolfeden.json")
    )
    if isinstance(wolfeden, Mapping):
        for key in ("local_basalt_max_concurrent_pups", "max_local_basalt_pups", "basalt_pup_cap"):
            if key not in wolfeden:
                continue
            cap = _coerce_cap(wolfeden[key])
            if cap is not None:
                cfg["max_concurrent"] = _clamp_cap(cap)
                cfg["source"] = "wolfeden.json"
                break

    # 4. Fleet policy (the only layer that also carries the spillover settings).
    policy = (
        fleet_policy_cfg
        if fleet_policy_cfg is not None
        else _read_json_dict(default_fleet_policy_path(home, environ))
    )
    if isinstance(policy, Mapping) and policy:
        if "basalt_pup_cap" in policy:
            cap = _coerce_cap(policy["basalt_pup_cap"])
            if cap is not None:
                cfg["max_concurrent"] = _clamp_cap(cap)
                cfg["source"] = "fleet_policy"
        if "allow_openrouter_spillover" in policy:
            allow = _coerce_bool(policy["allow_openrouter_spillover"])
            if allow is not None:
                cfg["allow_openrouter_spillover"] = allow
        model = _coerce_model(policy.get("spillover_model"))
        if model:
            cfg["spillover_model"] = model
        chain = _coerce_chain(policy.get("spillover_chain"))
        if chain:
            cfg["spillover_chain"] = chain

    # 5. Environment variables (highest precedence).
    for var in ("WOLFE_LOCAL_BASALT_MAX_CONCURRENT", "LOCAL_BASALT_MAX_CONCURRENT_PUPS"):
        if var not in environ:
            continue
        cap = _coerce_cap(environ.get(var))
        if cap is not None:
            cfg["max_concurrent"] = _clamp_cap(cap)
            cfg["source"] = "env"
            break

    return cfg


def effective_spillover_chain(cfg: Mapping[str, Any] | None) -> list[str]:
    """``spillover_model`` followed by the chain, deduplicated."""
    settings: Mapping[str, Any] = cfg or {}
    out: list[str] = []
    model = _coerce_model(settings.get("spillover_model")) or DEFAULT_SPILLOVER_MODEL
    out.append(model)
    for item in _coerce_chain(settings.get("spillover_chain")) or list(DEFAULT_SPILLOVER_CHAIN):
        if item not in out:
            out.append(item)
    return out


def spillover_meta_fields(
    *,
    spillover_from: str,
    spillover_to: str,
    active_at_launch: int,
    cap: int,
    chain_attempted: Any = None,
    reason: str = SPILLOVER_REASON_CAP_REACHED,
) -> dict[str, Any]:
    """The ``meta.json`` telemetry block written only when a spillover happens."""
    attempted = _coerce_chain(chain_attempted) or [_coerce_model(spillover_to) or spillover_to]
    return {
        "spillover_from": str(spillover_from),
        "spillover_to": str(spillover_to),
        "spillover_reason": str(reason),
        "local_basalt_active_at_launch": int(active_at_launch),
        "local_basalt_cap": int(cap),
        "spillover_chain_attempted": attempted,
    }


# --- slot locks ----------------------------------------------------------------


def _slot_index_from_name(name: str) -> int | None:
    """``"slot-3.lock"`` -> ``3``, anything else -> ``None``."""
    if not name.startswith("slot-") or not name.endswith(".lock"):
        return None
    middle = name[len("slot-") : -len(".lock")]
    if not middle.isdigit():
        return None
    index = int(middle)
    return index if index >= 1 else None


def _read_lock_payload(path: pathlib.Path) -> dict[str, Any] | None:
    """Parsed lock JSON, or ``None`` when the file is missing/empty/unparseable."""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            raw = fh.read()
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _payload_pid(payload: Mapping[str, Any]) -> int:
    try:
        value = int(payload.get("pid"))
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _file_mtime(path: pathlib.Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _remove_file(path: pathlib.Path) -> bool:
    try:
        os.unlink(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _scan_slot_locks(
    slots_dir: pathlib.Path, pid_checker: Callable[[int], bool], *, reap_stale: bool = False
) -> list[dict[str, Any]]:
    """Live slot locks, optionally deleting the ones whose owner PID is gone."""
    active: list[dict[str, Any]] = []
    try:
        entries = sorted(slots_dir.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return active

    now = time.time()
    for entry in entries:
        slot_index = _slot_index_from_name(entry.name)
        if slot_index is None:
            continue
        payload = _read_lock_payload(entry)
        if payload is None:
            # Empty or corrupt: a live contender mid-write, or a dead leftover.
            mtime = _file_mtime(entry)
            if mtime is None:
                continue  # vanished under us
            if (now - mtime) < SLOT_WRITE_GRACE_S:
                active.append({
                    "slot": slot_index,
                    "path": str(entry),
                    "pid": 0,
                    "run_id": "",
                    "model": "",
                    "acquired_at": None,
                    "pending_write": True,
                })
                continue
            if reap_stale:
                _remove_file(entry)
            continue
        owner_pid = _payload_pid(payload)
        if owner_pid <= 0 or not pid_checker(owner_pid):
            if reap_stale:
                _remove_file(entry)
            continue
        active.append({
            "slot": slot_index,
            "path": str(entry),
            "pid": owner_pid,
            "run_id": str(payload.get("run_id") or ""),
            "model": str(payload.get("model") or ""),
            "acquired_at": payload.get("acquired_at"),
            "pending_write": False,
        })
    return active


def _count_external_running_basalt(
    runs_dir: pathlib.Path,
    current_run_id: str,
    claimed_run_ids: set[str],
    pid_checker: Callable[[int], bool],
) -> int:
    """Running Basalt ``meta.json`` files no slot lock accounts for (the legacy path)."""
    total = 0
    try:
        metas = sorted(runs_dir.glob(_META_GLOB))
    except OSError:
        return 0
    for meta_path in metas:
        data = _read_json_dict(meta_path)
        if not data:
            continue
        if str(data.get("status") or "").strip().lower() != "running":
            continue
        run_id = str(data.get("run_id") or "")
        if run_id and (run_id == current_run_id or run_id in claimed_run_ids):
            continue
        if not (is_basalt_model(data.get("model")) or is_basalt_model(data.get("resolved_model"))):
            continue
        owner_pid = _payload_pid(data)
        if owner_pid <= 0 or not pid_checker(owner_pid):
            continue
        total += 1
    return total


class BasaltSlotLease:
    """One held slot lock; :meth:`release` deletes only this owner's file."""

    __slots__ = ("path", "slot", "pid", "run_id", "acquired_at", "_released")

    def __init__(
        self,
        path: Any,
        slot: int,
        pid: int,
        run_id: str,
        acquired_at: str | None = None,
    ) -> None:
        self.path = pathlib.Path(path)
        self.slot = int(slot)
        self.pid = int(pid)
        self.run_id = str(run_id)
        self.acquired_at = acquired_at or _utc_now_iso_ms()
        self._released = False

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"BasaltSlotLease(slot={self.slot}, pid={self.pid}, "
            f"run_id={self.run_id!r}, path={str(self.path)!r})"
        )

    def __enter__(self) -> "BasaltSlotLease":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.release()
        return False

    def release(self) -> bool:
        """Delete the lock file, but only while it is still ours; idempotent.

        Returns ``True`` once nothing of ours is left on disk, ``False`` when the
        lock was taken over (or the delete failed) so a caller can log it.
        """
        with _RELEASE_LOCK:
            if self._released:
                return True
            payload = _read_lock_payload(self.path)
            if payload is None:
                # Already gone (or unreadable): never delete a lock we cannot read.
                if not self.path.exists():
                    self._released = True
                    return True
                return False
            if _payload_pid(payload) != self.pid or str(payload.get("run_id") or "") != self.run_id:
                return False
            if not _remove_file(self.path):
                return False
            self._released = True
            return True


def _try_create_lock(
    slots_dir: pathlib.Path,
    slot_index: int,
    run_id: str,
    model: str,
    owner_pid: int,
) -> BasaltSlotLease | None:
    """Atomically claim ``slot-<index>.lock``; ``None`` when it is already taken."""
    path = slots_dir / f"slot-{slot_index}.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except (FileExistsError, OSError):
        return None
    acquired_at = _utc_now_iso_ms()
    payload = {
        "slot": int(slot_index),
        "pid": int(owner_pid),
        "run_id": str(run_id),
        "model": str(model),
        "acquired_at": acquired_at,
    }
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False)
            fh.write("\n")
    except OSError:
        _remove_file(path)
        return None
    return BasaltSlotLease(path, slot_index, owner_pid, run_id, acquired_at)


def acquire_slot(
    runs_dir: Any,
    run_id: str,
    model: str = "local-basalt",
    *,
    cap: int | None = None,
    pid: int | None = None,
    pid_checker: Callable[[int], bool] | None = None,
) -> tuple[BasaltSlotLease | None, int, bool]:
    """Claim a local-Basalt slot, or report that the cap is already reached.

    Returns ``(lease, active_at_launch, acquired)``. ``active_at_launch`` is the
    live Basalt count seen when the decision was made — the number to record as
    ``local_basalt_active_at_launch`` when the caller spills over instead.

    ``cap`` defaults to :func:`read_local_basalt_cap_config`; ``pid`` defaults to
    this process; ``pid_checker`` lets tests inject liveness without real PIDs.
    """
    checker = pid_checker or is_pid_alive
    runs_path = pathlib.Path(runs_dir)
    run_id_text = str(run_id)
    owner_pid = os.getpid() if pid is None else int(pid)
    if cap is None:
        cap = read_local_basalt_cap_config()["max_concurrent"]
    cap_int = _clamp_cap(cap)

    slots_dir = runs_path / SLOTS_DIRNAME
    try:
        slots_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    active_at_launch = 0
    for attempt in range(_ACQUIRE_MAX_ATTEMPTS):
        active = _scan_slot_locks(slots_dir, checker, reap_stale=True)
        claimed = {entry["run_id"] for entry in active if entry.get("run_id")}
        external = _count_external_running_basalt(runs_path, run_id_text, claimed, checker)
        active_at_launch = len(active) + external

        if active_at_launch >= cap_int:
            return None, active_at_launch, False

        for slot_index in range(1, cap_int + 1):
            lease = _try_create_lock(slots_dir, slot_index, run_id_text, model, owner_pid)
            if lease is not None:
                return lease, active_at_launch, True

        # Every free slot name was lost to a concurrent claim: rescan and retry.
        if attempt + 1 < _ACQUIRE_MAX_ATTEMPTS:
            time.sleep(_ACQUIRE_RETRY_SLEEP_S)

    return None, active_at_launch, False


def inspect_active_slots(
    runs_dir: Any,
    *,
    pid_checker: Callable[[int], bool] | None = None,
    reap_stale: bool = False,
) -> dict[str, Any]:
    """Diagnostics view: live slot locks plus unaccounted running Basalt metas."""
    checker = pid_checker or is_pid_alive
    runs_path = pathlib.Path(runs_dir)
    active = _scan_slot_locks(runs_path / SLOTS_DIRNAME, checker, reap_stale=reap_stale)
    claimed = {entry["run_id"] for entry in active if entry.get("run_id")}
    external = _count_external_running_basalt(runs_path, "", claimed, checker)
    return {
        "active_slots": active,
        "external_active_count": external,
        "total_active": len(active) + external,
    }
