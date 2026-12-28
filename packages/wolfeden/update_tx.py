"""WolfeDen A/B update-transaction state machine, G_n rollback, and the
``update-gate.v1`` Action Card facade (Bead wp-3qi.6).

Python stdlib only. Owns Zone C transaction state:

- ``update-tx.json``  — the A/B generation transaction record, written via
  write-temp -> fsync -> ``os.replace`` (atomic on NTFS and POSIX without
  Windows Developer Mode; spec §7 guarantee 1).
- ``active-generation.json`` — the live generation pointer, swapped back to
  ``G_n`` on rollback through the same atomic replace.
- ``generations/G_<n>/snapshot.json`` — the pre-swap ``G_n`` freeze: core
  SHA, plugin manifests, slot bindings, active-generation metadata and a
  SHA-256 archive of Zone C (spec §7 step 3).

The stage machine is strict (spec §7 mermaid):

    IDLE -> PREFLIGHT -> GATE_BLOCKED | STAGED
    GATE_BLOCKED -> PREFLIGHT | IDLE
    STAGED -> DRAINING -> SWAPPING -> VERIFYING -> COMMITTED | ROLLED_BACK
    SWAPPING -> ROLLED_BACK
    COMMITTED -> IDLE
    ROLLED_BACK -> GATE_BLOCKED

Any transition outside that graph raises :class:`InvalidTransitionError`
(a ``ValueError``). The startup reconciler (:func:`reconcile_on_startup`)
is the only recovery path allowed to force ``ROLLED_BACK`` from an
interrupted ``SWAPPING``/``VERIFYING`` or an expired transaction; it is a
recovery write, not a normal transition.

Every HTTP action behind :func:`handle_update_tx_request` sits behind the
Human/CEO wall (``handler._require_human_caller``): 401
``human_auth_required`` for unauthenticated callers, 403
``human_approval_required`` for agent-tier callers, and a ``confirm: true``
JSON body flag for every state mutation.

The local directory resolves as: explicit ``local_dir`` argument >
``WOLFEPACK_LOCAL_DIR`` environment variable > ``~/.wolfepack/local``.
Tests always pass an explicit temp dir (or use the sandbox env var) so the
live ``~/.wolfepack`` is never touched.
"""

from __future__ import annotations

import datetime as _datetime
import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs

import plugin_contracts as _pc
from plugin_contracts import SlotBindingsError, SlotBindingsStore, is_valid_plugin_id

TX_SCHEMA = "update-tx.v1"
ACTIVE_GENERATION_SCHEMA = "active-generation.v1"
GENERATION_SNAPSHOT_SCHEMA = "generation-snapshot.v1"

DEFAULT_LOCAL_DIR = Path.home() / ".wolfepack" / "local"
LOCAL_DIR_ENV_VAR = "WOLFEPACK_LOCAL_DIR"

VALID_CHANNELS: tuple[str, ...] = ("stable", "beta", "latest")

# --- Stage machine (spec §7) -------------------------------------------------

STAGE_IDLE = "IDLE"
STAGE_PREFLIGHT = "PREFLIGHT"
STAGE_GATE_BLOCKED = "GATE_BLOCKED"
STAGE_STAGED = "STAGED"
STAGE_DRAINING = "DRAINING"
STAGE_SWAPPING = "SWAPPING"
STAGE_VERIFYING = "VERIFYING"
STAGE_COMMITTED = "COMMITTED"
STAGE_ROLLED_BACK = "ROLLED_BACK"

STAGES: tuple[str, ...] = (
    STAGE_IDLE,
    STAGE_PREFLIGHT,
    STAGE_GATE_BLOCKED,
    STAGE_STAGED,
    STAGE_DRAINING,
    STAGE_SWAPPING,
    STAGE_VERIFYING,
    STAGE_COMMITTED,
    STAGE_ROLLED_BACK,
)

ALLOWED_TRANSITIONS: dict[str, tuple[str, ...]] = {
    STAGE_IDLE: (STAGE_PREFLIGHT,),
    STAGE_PREFLIGHT: (STAGE_STAGED, STAGE_GATE_BLOCKED),
    STAGE_GATE_BLOCKED: (STAGE_PREFLIGHT, STAGE_IDLE),
    STAGE_STAGED: (STAGE_DRAINING,),
    STAGE_DRAINING: (STAGE_SWAPPING,),
    STAGE_SWAPPING: (STAGE_VERIFYING, STAGE_ROLLED_BACK),
    STAGE_VERIFYING: (STAGE_COMMITTED, STAGE_ROLLED_BACK),
    STAGE_COMMITTED: (STAGE_IDLE,),
    STAGE_ROLLED_BACK: (STAGE_GATE_BLOCKED,),
}

# Stages a crash/power-loss can leave behind (spec §7 step 3: the startup
# reconciler restores prevCoreSha + G_n for these).
INTERRUPTED_STAGES: tuple[str, ...] = (STAGE_SWAPPING, STAGE_VERIFYING)
# Stages with nothing left to reconcile.
SETTLED_STAGES: tuple[str, ...] = (STAGE_IDLE, STAGE_COMMITTED, STAGE_ROLLED_BACK)
# A VERIFYING record newer than this at startup is the *planned* restart
# hand-off (the outgoing process records VERIFYING as the Boot Watchdog arms);
# the watchdog commits it once the new process has stayed up. Only a STALE
# VERIFYING (previous process died mid-verify and this boot is a much later
# recovery) is rolled back by the reconciler. Crash-loop detection (>=2
# crashes in 60s) belongs to the restart supervisor, not the reconciler.
VERIFYING_STALE_AFTER_S = 300.0

DEFAULT_TX_TTL_HOURS = 24.0
# Windows file-lock retry budget for rollback restores (spec §7: "<=30s").
DEFAULT_ROLLBACK_BUDGET_S = 30.0
DEFAULT_RETRY_BASE_INTERVAL_S = 0.25
_HISTORY_CAP = 10
_MAX_CARD_OPTIONS = 24
_ZONE_C_HASH_MAX_FILES = 4000
_ZONE_C_HASH_MAX_FILE_BYTES = 8 * 1024 * 1024

_FILE_LOCK = threading.RLock()
_SLOT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_GEN_DIR_RE = re.compile(r"^G_(\d{4})$")


class UpdateTxError(ValueError):
    """Zone C transaction persistence or validation failed (fail-closed)."""


class InvalidTransitionError(UpdateTxError):
    """Raised when a stage transition is not in the spec §7 graph."""


class TransactionConflictError(UpdateTxError):
    """Raised when an action is refused because of the current tx state."""


# --- Paths & time -------------------------------------------------------------


def resolve_local_dir(local_dir: Path | str | None = None) -> Path:
    """Explicit argument wins, then ``WOLFEPACK_LOCAL_DIR``, then the default."""
    if local_dir is not None:
        return Path(local_dir)
    env = os.environ.get(LOCAL_DIR_ENV_VAR)
    if env and env.strip():
        return Path(env.strip())
    return DEFAULT_LOCAL_DIR


def tx_path(local_dir: Path | str | None = None) -> Path:
    return resolve_local_dir(local_dir) / "update-tx.json"


def active_generation_path(local_dir: Path | str | None = None) -> Path:
    return resolve_local_dir(local_dir) / "active-generation.json"


def slot_bindings_path(local_dir: Path | str | None = None) -> Path:
    return resolve_local_dir(local_dir) / "slot-bindings.json"


def generations_dir(local_dir: Path | str | None = None) -> Path:
    return resolve_local_dir(local_dir) / "generations"


def snapshot_path(generation: str, local_dir: Path | str | None = None) -> Path:
    gen = str(generation or "").strip()
    if not _GEN_DIR_RE.match(gen):
        raise UpdateTxError(f"generation id must look like G_0001, got {generation!r}")
    return generations_dir(local_dir) / gen / "snapshot.json"


def _utc_now() -> _datetime.datetime:
    return _datetime.datetime.now(_datetime.timezone.utc)


def _iso(dt: _datetime.datetime | None) -> str:
    dt = dt if dt is not None else _utc_now()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_datetime.timezone.utc)
    return dt.astimezone(_datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: Any) -> _datetime.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = _datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_datetime.timezone.utc)
    return dt


def _resolve_clock(
    now: _datetime.datetime | None,
    clock: Callable[[], float] | None,
    sleep_fn: Callable[[float], None] | None,
) -> tuple[Callable[[], float], Callable[[float], None]]:
    return (clock or time.monotonic), (sleep_fn or time.sleep)


# --- Atomic writes (spec §7 guarantee 1) --------------------------------------


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """write-temp -> fsync -> ``os.replace``; refuses symlink targets."""
    if path.is_symlink():
        raise UpdateTxError(f"refusing to write through symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{_uuid_hex8()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _uuid_hex8() -> str:
    return uuid.uuid4().hex[:8]


def _atomic_write_json_with_retry(
    path: Path,
    payload: dict[str, Any],
    *,
    budget_s: float = DEFAULT_ROLLBACK_BUDGET_S,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Atomic write that retries Windows file locks inside a wall-clock budget.

    Returns ``{"attempts": n, "locked_seconds": s}``. Raises ``UpdateTxError``
    when the budget is exhausted and the file is still locked — the caller
    (rollback path) records the failure instead of blocking the server.
    """
    mono, nap = _resolve_clock(None, clock, sleep_fn)
    started = mono()
    interval = DEFAULT_RETRY_BASE_INTERVAL_S
    attempts = 0
    while True:
        attempts += 1
        try:
            _atomic_write_json(path, payload)
            return {"attempts": attempts, "locked_seconds": round(mono() - started, 3)}
        except PermissionError as exc:
            # Windows: a plugin worker or indexer may still hold the handle.
            elapsed = mono() - started
            if elapsed >= budget_s:
                raise UpdateTxError(
                    f"file lock not cleared within {budget_s:.0f}s budget for {path} "
                    f"after {attempts} attempt(s): {exc}"
                ) from exc
            nap(interval)
            interval = min(interval * 2, 2.0)


# --- Transaction record lifecycle ---------------------------------------------


def _validate_record(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise UpdateTxError("update-tx.json must contain a JSON object")
    if data.get("schema") != TX_SCHEMA:
        raise UpdateTxError(f"update-tx.json schema must be '{TX_SCHEMA}', got {data.get('schema')!r}")
    tx_id = data.get("txId")
    if not isinstance(tx_id, str) or not tx_id.strip():
        raise UpdateTxError("update-tx.json must carry a non-empty txId")
    channel = data.get("channel")
    if channel not in VALID_CHANNELS:
        raise UpdateTxError(f"update-tx.json channel must be one of {VALID_CHANNELS}, got {channel!r}")
    for field in ("targetRef", "prevCoreSha"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise UpdateTxError(f"update-tx.json must carry a non-empty {field}")
    stage = data.get("stage")
    if stage not in STAGES:
        raise UpdateTxError(f"update-tx.json stage {stage!r} is not a known stage")
    return data


def read_tx(local_dir: Path | str | None = None) -> dict[str, Any] | None:
    """Load ``update-tx.json``; ``None`` when absent; fail-closed when corrupt."""
    path = tx_path(local_dir)
    with _FILE_LOCK:
        if not path.exists() and not path.is_symlink():
            return None
        if path.is_symlink():
            raise UpdateTxError(f"refusing to read update-tx through symlink: {path}")
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise UpdateTxError(f"cannot read update-tx.json: {exc}") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise UpdateTxError(f"update-tx.json is not valid JSON: {exc}") from exc
        return _validate_record(data)


def write_tx(tx: dict[str, Any], *, local_dir: Path | str | None = None) -> dict[str, Any]:
    """Validate and atomically persist a full tx record (no stage change)."""
    _validate_record(tx)
    with _FILE_LOCK:
        _atomic_write_json(tx_path(local_dir), tx)
    return tx


def _next_tx_id(existing: dict[str, Any] | None, now: _datetime.datetime) -> str:
    date_str = now.strftime("%Y%m%d")
    prefix = f"tx_{date_str}_"
    seq = 1
    if existing:
        old_id = str(existing.get("txId") or "")
        if old_id.startswith(prefix):
            try:
                seq = int(old_id[len(prefix):]) + 1
            except ValueError:
                seq = 1
    return f"{prefix}{seq:02d}"


def create_tx(
    *,
    channel: str,
    target_ref: str,
    prev_core_sha: str,
    target_core_sha: str | None = None,
    target_version: str | None = None,
    local_dir: Path | str | None = None,
    now: _datetime.datetime | None = None,
    tx_id: str | None = None,
    ttl_hours: float | None = DEFAULT_TX_TTL_HOURS,
) -> dict[str, Any]:
    """Open a fresh ``IDLE`` transaction, replacing a settled one only.

    Refuses (``TransactionConflictError``) while another transaction is
    in flight — a single ``update-tx.json`` can only carry one live tx.
    """
    if channel not in VALID_CHANNELS:
        raise UpdateTxError(f"channel must be one of {VALID_CHANNELS}, got {channel!r}")
    if not isinstance(target_ref, str) or not target_ref.strip():
        raise UpdateTxError("target_ref must be a non-empty string")
    if not isinstance(prev_core_sha, str) or not prev_core_sha.strip():
        raise UpdateTxError("prev_core_sha must be a non-empty string")
    now_dt = now if now is not None else _utc_now()
    with _FILE_LOCK:
        existing = read_tx(local_dir=local_dir)
        if existing is not None and existing.get("stage") not in SETTLED_STAGES:
            raise TransactionConflictError(
                f"update transaction {existing.get('txId')} is already in stage "
                f"{existing.get('stage')}; settle it before opening a new one"
            )
        record: dict[str, Any] = {
            "schema": TX_SCHEMA,
            "txId": tx_id.strip() if isinstance(tx_id, str) and tx_id.strip() else _next_tx_id(existing, now_dt),
            "channel": channel,
            "targetRef": target_ref.strip(),
            "prevCoreSha": prev_core_sha.strip(),
            "stage": STAGE_IDLE,
            "snapshotGen": None,
            "createdAt": _iso(now_dt),
            "updatedAt": _iso(now_dt),
            "expiresAt": None,
            "gate": None,
            "quarantinedPlugins": [],
            "history": [],
        }
        if target_core_sha is not None:
            record["targetCoreSha"] = str(target_core_sha)
        if target_version is not None:
            record["targetVersion"] = str(target_version)
        if ttl_hours is not None:
            try:
                hours = float(ttl_hours)
            except (TypeError, ValueError) as exc:
                raise UpdateTxError(f"ttl_hours must be a number or None: {exc}") from exc
            if hours > 0:
                record["expiresAt"] = _iso(now_dt + _datetime.timedelta(hours=hours))
        _atomic_write_json(tx_path(local_dir), record)
        return record


def transition_tx(
    tx: dict[str, Any],
    new_stage: str,
    *,
    local_dir: Path | str | None = None,
    now: _datetime.datetime | None = None,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Advance the tx along the spec §7 graph; anything else raises.

    ``InvalidTransitionError`` (a ``ValueError``) for edges outside
    ``ALLOWED_TRANSITIONS``. ``fields`` merges extra record keys but may
    never override ``schema``/``txId``/``stage``.
    """
    _validate_record(tx)
    current = str(tx.get("stage"))
    if new_stage not in STAGES:
        raise InvalidTransitionError(f"unknown update-tx stage {new_stage!r}")
    allowed = ALLOWED_TRANSITIONS.get(current, ())
    if new_stage not in allowed:
        raise InvalidTransitionError(
            f"update-tx transition {current} -> {new_stage} is not allowed "
            f"(allowed from {current}: {', '.join(allowed) or 'none'})"
        )
    updated = dict(tx)
    updated["stage"] = new_stage
    updated["updatedAt"] = _iso(now)
    history = list(updated.get("history") or [])
    history.append({"from": current, "to": new_stage, "at": updated["updatedAt"]})
    updated["history"] = history[-_HISTORY_CAP:]
    if fields:
        for key, value in fields.items():
            if key in ("schema", "txId", "stage"):
                raise UpdateTxError(f"transition fields may not override {key!r}")
            updated[key] = value
    with _FILE_LOCK:
        _atomic_write_json(tx_path(local_dir), updated)
    return updated


def mark_rolled_back(
    tx: dict[str, Any],
    *,
    reason: str,
    restore: dict[str, Any] | None = None,
    local_dir: Path | str | None = None,
    now: _datetime.datetime | None = None,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    budget_s: float = DEFAULT_ROLLBACK_BUDGET_S,
) -> dict[str, Any]:
    """Recovery write: force the record to ``ROLLED_BACK`` from any unsettled
    stage. Only the startup reconciler / crash recovery may call this — it is
    deliberately not part of ``transition_tx``."""
    _validate_record(tx)
    current = str(tx.get("stage"))
    if current in SETTLED_STAGES:
        raise InvalidTransitionError(
            f"update-tx is already settled in {current}; refusing forced rollback"
        )
    updated = dict(tx)
    updated["stage"] = STAGE_ROLLED_BACK
    updated["updatedAt"] = _iso(now)
    updated["rolledBackAt"] = updated["updatedAt"]
    updated["rollbackReason"] = str(reason or "")
    updated["rollbackRestore"] = dict(restore or {})
    history = list(updated.get("history") or [])
    history.append({"from": current, "to": STAGE_ROLLED_BACK, "at": updated["updatedAt"], "forced": True})
    updated["history"] = history[-_HISTORY_CAP:]
    mono, nap = _resolve_clock(None, clock, sleep_fn)
    try:
        write_info = _atomic_write_json_with_retry(
            tx_path(local_dir), updated, budget_s=budget_s, clock=mono, sleep_fn=nap
        )
        updated["rollbackWrite"] = write_info
    except UpdateTxError as exc:
        # Fail-closed: the record stays unwritable; surface the lock failure
        # to the caller (reconcile_on_startup reports it) rather than
        # pretending the rollback persisted.
        raise
    return updated


# --- active-generation.json & G_n snapshots ------------------------------------


def read_active_generation(local_dir: Path | str | None = None) -> dict[str, Any] | None:
    path = active_generation_path(local_dir)
    with _FILE_LOCK:
        if not path.exists() and not path.is_symlink():
            return None
        if path.is_symlink():
            raise UpdateTxError(f"refusing to read active-generation.json through symlink: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UpdateTxError(f"active-generation.json is unreadable or invalid: {exc}") from exc
        if not isinstance(data, dict):
            raise UpdateTxError("active-generation.json must contain a JSON object")
        return data


def write_active_generation(
    payload: dict[str, Any],
    *,
    local_dir: Path | str | None = None,
    now: _datetime.datetime | None = None,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    budget_s: float = DEFAULT_ROLLBACK_BUDGET_S,
) -> dict[str, Any]:
    """Atomically flip the live generation pointer (rollback path retries)."""
    record = dict(payload)
    record.setdefault("schema", ACTIVE_GENERATION_SCHEMA)
    record["updatedAt"] = _iso(now)
    mono, nap = _resolve_clock(None, clock, sleep_fn)
    with _FILE_LOCK:
        _atomic_write_json_with_retry(
            active_generation_path(local_dir), record, budget_s=budget_s, clock=mono, sleep_fn=nap
        )
    return record


def next_generation_id(local_dir: Path | str | None = None) -> str:
    root = generations_dir(local_dir)
    highest = 0
    try:
        children = list(root.iterdir())
    except OSError:
        children = []
    for child in children:
        match = _GEN_DIR_RE.match(child.name)
        if match and child.is_dir():
            highest = max(highest, int(match.group(1)))
    return f"G_{highest + 1:04d}"


def archive_zone_c_sha256(
    zone_c_dir: Path | str | None,
    *,
    local_dir: Path | str | None = None,
    max_files: int = _ZONE_C_HASH_MAX_FILES,
    max_file_bytes: int = _ZONE_C_HASH_MAX_FILE_BYTES,
) -> dict[str, str]:
    """SHA-256 archive of Zone C (spec §7 step 3), excluding the transaction
    file itself and the ``generations/`` archive tree."""
    root = Path(zone_c_dir) if zone_c_dir is not None else resolve_local_dir(local_dir)
    digest: dict[str, str] = {}
    if not root.is_dir():
        return digest
    exclude = {"update-tx.json", "generations"}
    count = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.split("/", 1)[0] in exclude:
            continue
        if count >= max_files:
            break
        try:
            if path.stat().st_size > max_file_bytes:
                continue
            data = path.read_bytes()
        except OSError:
            continue
        digest[rel] = hashlib.sha256(data).hexdigest()
        count += 1
    return digest


def snapshot_generation(
    *,
    local_dir: Path | str | None = None,
    generation: str | None = None,
    core_sha: str | None = None,
    plugin_manifests: dict[str, Any] | None = None,
    plugin_registry: dict[str, Any] | None = None,
    slot_bindings: dict[str, Any] | None = None,
    active_generation: dict[str, Any] | None = None,
    zone_c_dir: Path | str | None = None,
    zone_c_sha256: dict[str, str] | None = None,
    now: _datetime.datetime | None = None,
) -> dict[str, Any]:
    """Freeze ``G_n`` before the swap: core SHA + manifests + bindings +
    active-generation metadata + the Zone C SHA-256 archive.

    ``G_n`` names the generation being *preserved*: by default it is the
    live ``active-generation.json`` pointer when that reads cleanly, so the
    snapshot directory and the restored pointer always agree. Falls back to
    the next unused ``G_<n>`` id when no live pointer exists yet.
    """
    if active_generation is None:
        try:
            active_generation = read_active_generation(local_dir=local_dir)
        except UpdateTxError:
            active_generation = None
    if generation:
        gen = str(generation).strip()
    else:
        live = str((active_generation or {}).get("generation") or "").strip()
        gen = live if _GEN_DIR_RE.match(live) else next_generation_id(local_dir=local_dir)
    if not _GEN_DIR_RE.match(gen):
        raise UpdateTxError(f"generation id must look like G_0001, got {gen!r}")
    if zone_c_sha256 is None:
        zone_c_sha256 = archive_zone_c_sha256(zone_c_dir, local_dir=local_dir)
    payload: dict[str, Any] = {
        "schema": GENERATION_SNAPSHOT_SCHEMA,
        "generation": gen,
        "createdAt": _iso(now),
        "coreSha": str(core_sha) if core_sha else None,
        "activeGeneration": active_generation,
        "pluginRegistry": plugin_registry,
        "pluginManifests": dict(plugin_manifests or {}),
        "slotBindings": slot_bindings,
        "zoneCSha256": zone_c_sha256,
    }
    path = snapshot_path(gen, local_dir=local_dir)
    with _FILE_LOCK:
        _atomic_write_json(path, payload)
    return payload


def read_generation_snapshot(
    generation: str,
    *,
    local_dir: Path | str | None = None,
) -> dict[str, Any] | None:
    path = snapshot_path(generation, local_dir=local_dir)
    with _FILE_LOCK:
        if not path.exists():
            return None
        if path.is_symlink():
            raise UpdateTxError(f"refusing to read snapshot through symlink: {path}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise UpdateTxError(f"generation snapshot {generation} is unreadable: {exc}") from exc
        if not isinstance(data, dict) or data.get("schema") != GENERATION_SNAPSHOT_SCHEMA:
            raise UpdateTxError(f"generation snapshot {generation} has the wrong schema")
        return data


def restore_generation_snapshot(
    tx: dict[str, Any],
    *,
    local_dir: Path | str | None = None,
    now: _datetime.datetime | None = None,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    budget_s: float = DEFAULT_ROLLBACK_BUDGET_S,
) -> dict[str, Any]:
    """Atomically flip ``active-generation.json`` back to the tx's ``G_n``.

    Windows file locks are retried inside ``budget_s`` (default 30s). Never
    raises for a missing/unreadable snapshot — reports instead, so the
    rollback record can still be written (fail-closed, no dead end).
    """
    mono, nap = _resolve_clock(None, clock, sleep_fn)
    gen = str(tx.get("snapshotGen") or "").strip()
    if not gen:
        return {"restored": False, "reason": "no_snapshot_gen"}
    try:
        snap = read_generation_snapshot(gen, local_dir=local_dir)
    except UpdateTxError as exc:
        return {"restored": False, "reason": "snapshot_unreadable", "generation": gen, "error": str(exc)}
    if snap is None:
        return {"restored": False, "reason": "snapshot_missing", "generation": gen}
    captured = snap.get("activeGeneration")
    if isinstance(captured, dict) and captured:
        payload = dict(captured)
    else:
        payload = {"generation": gen}
    payload["generation"] = payload.get("generation") or gen
    if not payload.get("coreSha"):
        payload["coreSha"] = snap.get("coreSha") or tx.get("prevCoreSha")
    payload["restoredFrom"] = f"update-tx rollback {tx.get('txId')}"
    try:
        write_info = write_active_generation(
            payload,
            local_dir=local_dir,
            now=now,
            clock=mono,
            sleep_fn=nap,
            budget_s=budget_s,
        )
    except UpdateTxError as exc:
        return {"restored": False, "reason": "retry_budget_exhausted", "generation": gen, "error": str(exc)}
    return {
        "restored": True,
        "generation": gen,
        "coreSha": payload.get("coreSha"),
        "attempts": write_info.get("attempts"),
        "lockedSeconds": write_info.get("locked_seconds"),
    }


# --- Startup reconciler (spec §7 step 3) ---------------------------------------


def _tx_is_expired(tx: dict[str, Any], now: _datetime.datetime) -> bool:
    expires_at = _parse_iso(tx.get("expiresAt"))
    if expires_at is None:
        return False
    now_dt = now if now.tzinfo is not None else now.replace(tzinfo=_datetime.timezone.utc)
    return now_dt >= expires_at


def reconcile_on_startup(
    *,
    local_dir: Path | str | None = None,
    now: _datetime.datetime | None = None,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    budget_s: float = DEFAULT_ROLLBACK_BUDGET_S,
    verifying_stale_after_s: float = VERIFYING_STALE_AFTER_S,
) -> dict[str, Any]:
    """Run once at server start.

    Rolls back when a transaction was interrupted mid-swap (crash, power
    loss, Windows lock) or when ``expiresAt`` has passed in any unsettled
    stage: restore ``prevCoreSha`` + ``G_n``, atomically flip
    ``active-generation.json``, mark ``ROLLED_BACK`` and build the
    plain-English rollback Action Card.

    ``SWAPPING`` at startup is always an interruption (the outgoing process
    records ``VERIFYING`` as the Boot Watchdog arms, so a fresh ``VERIFYING``
    never reaches this function on the planned path). A ``VERIFYING`` record
    *stale* by more than ``verifying_stale_after_s`` is treated as a
    mid-verify crash too; a fresh one is left for the Pulse boot watchdog to
    commit. Healthy or absent transactions are left untouched.
    """
    now_dt = now if now is not None else _utc_now()
    try:
        tx = read_tx(local_dir=local_dir)
    except UpdateTxError as exc:
        return {"reconciled": False, "reason": "tx_unreadable", "error": str(exc)}
    if tx is None:
        return {"reconciled": False, "reason": "no_tx"}
    stage = str(tx.get("stage"))
    if stage in SETTLED_STAGES:
        return {"reconciled": False, "reason": f"settled:{stage}", "txId": tx.get("txId")}
    expired = _tx_is_expired(tx, now_dt)
    interrupted = stage == STAGE_SWAPPING
    if stage == STAGE_VERIFYING and not expired:
        verifying_at = _parse_iso(tx.get("verifyingAt")) or _parse_iso(tx.get("updatedAt"))
        if verifying_at is not None:
            age_s = (now_dt - verifying_at).total_seconds()
            if 0 <= age_s <= verifying_stale_after_s:
                return {
                    "reconciled": False,
                    "reason": "verify_watchdog_armed",
                    "txId": tx.get("txId"),
                    "stage": stage,
                    "verifyingAgeS": round(age_s, 1),
                }
        # No usable timestamp (malformed record) -> fail closed.
        interrupted = True
    if not (interrupted or expired):
        return {"reconciled": False, "reason": "healthy", "txId": tx.get("txId"), "stage": stage}
    reason = "interrupted_swap" if interrupted else "tx_expired"
    restore = restore_generation_snapshot(
        tx, local_dir=local_dir, now=now_dt, clock=clock, sleep_fn=sleep_fn, budget_s=budget_s
    )
    try:
        rolled = mark_rolled_back(
            tx,
            reason=reason,
            restore=restore,
            local_dir=local_dir,
            now=now_dt,
            clock=clock,
            sleep_fn=sleep_fn,
            budget_s=budget_s,
        )
    except UpdateTxError as exc:
        return {
            "reconciled": False,
            "reason": "rollback_record_unwritable",
            "txId": tx.get("txId"),
            "fromStage": stage,
            "restore": restore,
            "error": str(exc),
        }
    card = build_rollback_action_card(rolled, restore)
    return {
        "reconciled": True,
        "action": "rolled_back",
        "txId": rolled.get("txId"),
        "fromStage": stage,
        "interrupted": interrupted,
        "expired": expired,
        "restore": restore,
        "rollbackCard": card,
    }


# --- Action Cards (update-gate.v1 / rollback) -----------------------------------


def _api_action_from_gate_api(api: str) -> dict[str, Any]:
    """Map a gate action's ``api`` string onto a client-safe ``api_action``.

    The browser allowlist (``ACTION_CARD_API_ALLOWLIST``) rejects query
    strings in ``path``, so ``?slot=...&owner=...`` style params move into
    the JSON body next to the required ``confirm: true`` flag.
    """
    api = str(api).strip()
    if "?" in api:
        base, qs = api.split("?", 1)
    else:
        base, qs = api, ""
    body: dict[str, Any] = {"confirm": True}
    for key, values in parse_qs(qs, keep_blank_values=True).items():
        value: Any = values[0] if len(values) == 1 else values
        if key == "partial":
            body["partial"] = value in ("1", "true", True, 1)
        else:
            body[key] = value
    return {"method": "POST", "path": base, "body": body}


def _option_style(label: str, action: dict[str, Any]) -> str:
    label_l = label.lower()
    if "quarantine" in label_l:
        return "primary"  # the zero-deadlock escape hatch
    if "graduate" in label_l or "bind slot" in label_l:
        return "danger"
    if "stay pinned" in label_l or "cancel" in label_l:
        return "ghost"
    tier = action.get("tier")
    if isinstance(tier, int) and tier >= 3:
        return "danger"
    return "secondary"


def build_gate_action_card(tx: dict[str, Any] | None, *, now: _datetime.datetime | None = None) -> dict[str, Any] | None:
    """Render the tx's open ``update-gate.v1`` conditions as a decision card.

    Returns ``None`` when there is nothing to act on. A ``GATE_BLOCKED`` tx
    always keeps at least the "Stay Pinned" escape hatch so the user can
    never be deadlocked by a malformed gate.
    """
    if not isinstance(tx, dict):
        return None
    gate = tx.get("gate") if isinstance(tx.get("gate"), dict) else {}
    tx_id = str(tx.get("txId") or "unknown")
    stage = str(tx.get("stage") or "")
    conditions = [
        c
        for c in (gate.get("conditions") or [])
        if isinstance(c, dict) and c.get("state") == "open"
    ]
    if not conditions and stage != STAGE_GATE_BLOCKED:
        return None
    target = gate.get("target") if isinstance(gate.get("target"), dict) else {}
    options: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for cond in conditions:
        actions = cond.get("actions") if isinstance(cond.get("actions"), list) else []
        for action in actions:
            if not isinstance(action, dict):
                continue
            label = str(action.get("label") or "").strip()
            api = str(action.get("api") or "").strip()
            if not label or not api:
                continue
            key = (label, api)
            if key in seen:
                continue
            seen.add(key)
            options.append(
                {
                    "id": f"opt_{len(options) + 1}",
                    "label": label,
                    "style": _option_style(label, action),
                    "reply_text": label,
                    "api_action": _api_action_from_gate_api(api),
                }
            )
    if not options:
        options.append(
            {
                "id": "opt_1",
                "label": "Stay Pinned on Current Version",
                "style": "ghost",
                "reply_text": "Stay pinned on the current version.",
                "api_action": {
                    "method": "POST",
                    "path": f"/api/updates/tx/{tx_id}/cancel",
                    "body": {"confirm": True},
                },
            }
        )
    options = options[:_MAX_CARD_OPTIONS]
    version = str(target.get("version") or tx.get("targetVersion") or tx.get("targetRef") or "new version")
    summary = str(gate.get("headline") or "").strip()
    if not summary:
        summary = (
            f"Update to {version} is paused until {len(conditions)} "
            f"{'condition is' if len(conditions) == 1 else 'conditions are'} met."
        )
    return {
        "id": f"update-gate-{tx_id}",
        "title": f"Update Gate — {version}",
        "summary": summary,
        "context_pills": [
            {"label": "tx", "value": tx_id},
            {"label": "stage", "value": stage},
            {"label": "conditions", "value": len(conditions)},
        ],
        "options": options,
        "meta": {
            "schema": _pc.UPDATE_GATE_SCHEMA,
            "txId": tx_id,
            "stage": stage,
            "generatedAt": _iso(now),
        },
    }


def build_rollback_action_card(tx: dict[str, Any], restore: dict[str, Any] | None = None) -> dict[str, Any]:
    """Plain-English card for the reconciler's rollback (spec §7 step 3)."""
    restore = restore if isinstance(restore, dict) else {}
    tx_id = str(tx.get("txId") or "unknown")
    gen = str(tx.get("snapshotGen") or restore.get("generation") or "the previous generation")
    reason = str(tx.get("rollbackReason") or "").strip() or "an interrupted or expired update"
    restored = bool(restore.get("restored"))
    if restored:
        summary = (
            f"Update transaction {tx_id} was rolled back ({reason}). "
            f"Live state was restored to generation {gen} atomically; "
            f"you stay pinned on the current version."
        )
    else:
        summary = (
            f"Update transaction {tx_id} was rolled back ({reason}), but restoring "
            f"generation {gen} did not complete ({restore.get('reason', 'unknown')}). "
            f"Check ~/.wolfepack/local/generations/{gen} before retrying."
        )
    return {
        "id": f"update-rollback-{tx_id}",
        "title": "Update Rolled Back — Staying on Current Version",
        "summary": summary,
        "context_pills": [
            {"label": "tx", "value": tx_id},
            {"label": "generation", "value": gen},
            {"label": "restored", "value": "yes" if restored else "no"},
        ],
        "options": [
            {
                "id": "ack",
                "label": "Acknowledge",
                "style": "secondary",
                "reply_text": f"Acknowledged update rollback for {tx_id}.",
            }
        ],
        "meta": {"schema": TX_SCHEMA, "txId": tx_id, "restored": restored},
    }


def render_gate_card_fence(card: dict[str, Any] | None) -> str:
    """Fenced ```action-card block the ledger extractor understands."""
    if not isinstance(card, dict):
        return ""
    return "```action-card\n" + json.dumps(card, indent=2) + "\n```"


# --- Plugin worker registry & teardown hook (Pulse interlock, spec §7 step 2) --


_PLUGIN_HOSTS: list[Any] = []
_PLUGIN_HOSTS_LOCK = threading.Lock()
DEFAULT_TEARDOWN_GRACE_S = 5.0
DEFAULT_TEARDOWN_ATTEMPTS = 3


def register_plugin_host(host: Any) -> None:
    with _PLUGIN_HOSTS_LOCK:
        if host not in _PLUGIN_HOSTS:
            _PLUGIN_HOSTS.append(host)


def unregister_plugin_host(host: Any) -> None:
    with _PLUGIN_HOSTS_LOCK:
        try:
            _PLUGIN_HOSTS.remove(host)
        except ValueError:
            pass


def registered_plugin_hosts() -> list[Any]:
    with _PLUGIN_HOSTS_LOCK:
        return list(_PLUGIN_HOSTS)


def default_worker_teardown(
    *,
    safe_mode: bool = False,
    grace_s: float = DEFAULT_TEARDOWN_GRACE_S,
    attempts: int = DEFAULT_TEARDOWN_ATTEMPTS,
    sleep_fn: Callable[[float], None] | None = None,
) -> dict[str, Any]:
    """Stop registered plugin workers before the A/B swap (spec §7 step 2:
    Job Object teardown clears every Windows file/port lock).

    In ``safe_mode`` only bundled workers are stopped; third-party workers
    are left in standby (``safe_mode_skipped``), mirroring ``PluginHost``.
    Per-host failures are retried ``attempts`` times and reported, never
    raised — a teardown hiccup must not strand the drain.
    """
    nap = sleep_fn or time.sleep
    stopped: list[str] = []
    skipped: list[str] = []
    errors: list[dict[str, Any]] = []
    for host in registered_plugin_hosts():
        label = type(host).__name__
        for attempt in range(1, max(1, attempts) + 1):
            try:
                if not safe_mode:
                    ids = list(host.health().keys())
                    host.stop_all(grace_s=grace_s)
                    stopped.extend(ids)
                else:
                    for pid in list(host.health().keys()):
                        worker = host.get_worker(pid)
                        spec = getattr(worker, "spec", None)
                        if getattr(spec, "bundled", False):
                            worker.stop(grace_s=grace_s)
                            stopped.append(pid)
                        else:
                            skipped.append(pid)
                break
            except Exception as exc:  # noqa: BLE001 — teardown is best-effort
                if attempt >= max(1, attempts):
                    errors.append({"host": label, "error": str(exc)})
                else:
                    nap(0.5 * attempt)
    return {
        "ok": not errors,
        "safeMode": bool(safe_mode),
        "stopped": stopped,
        "skipped": skipped,
        "errors": errors,
    }


# --- HTTP facade: /api/updates/tx/* (Human/CEO gated) --------------------------


def _open_conditions(tx: dict[str, Any]) -> list[dict[str, Any]]:
    gate = tx.get("gate") if isinstance(tx.get("gate"), dict) else {}
    return [
        c
        for c in (gate.get("conditions") or [])
        if isinstance(c, dict) and c.get("state") == "open"
    ]


def _resolve_or_repreflight(
    tx: dict[str, Any],
    *,
    local_dir: Path | str | None,
    now: _datetime.datetime | None,
) -> tuple[dict[str, Any], bool]:
    """Write condition-state changes; when no open condition remains and the
    tx is GATE_BLOCKED, move it back to PREFLIGHT for a re-run."""
    remaining = len(_open_conditions(tx))
    transitioned = False
    if tx.get("stage") == STAGE_GATE_BLOCKED and remaining == 0:
        tx = transition_tx(tx, STAGE_PREFLIGHT, local_dir=local_dir, now=now, fields={"rePreflightAt": _iso(now)})
        transitioned = True
    else:
        tx = write_tx(tx, local_dir=local_dir)
    return tx, transitioned


def _handle_tx_status(handler: Any, query: dict[str, Any] | None, *, srv: Any) -> bool:
    caller = handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg="Update transaction status is restricted to Human/CEO",
        drain_body=False,
    )
    if caller is None:
        return True
    if bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(
            200,
            {"ok": True, "demo": True, "tx": None, "stage": STAGE_IDLE, "gate": None, "gateCard": None},
        )
        return True
    try:
        tx = read_tx()
    except UpdateTxError as exc:
        handler._json(409, {"ok": False, "code": "tx_invalid", "error": str(exc)})
        return True
    gate = tx.get("gate") if isinstance(tx, dict) and isinstance(tx.get("gate"), dict) else None
    card = build_gate_action_card(tx) if tx is not None else None
    handler._json(
        200,
        {
            "ok": True,
            "tx": tx,
            "stage": (tx or {}).get("stage", STAGE_IDLE),
            "gate": gate,
            "gateCard": card,
            "generatedAt": _iso(_utc_now()),
        },
    )
    return True


def _handle_tx_action(
    handler: Any,
    segs: list[str],
    query: dict[str, Any] | None,
    *,
    srv: Any,
) -> bool:
    caller = handler._require_human_caller(
        agent_code="human_approval_required",
        agent_msg="Update transaction actions require Human/CEO approval",
        drain_body=True,
    )
    if caller is None:
        return True
    if bool(getattr(srv, "DEMO_MODE", False)):
        handler._json(403, {"ok": False, "code": "demo_mode", "error": "Demo mode is read-only"})
        return True
    try:
        body = handler._read_json_body(max_bytes=16_384)
    except Exception as exc:  # noqa: BLE001 — any body parse failure is a 400
        handler._json(400, {"ok": False, "code": "invalid_body", "error": str(exc)})
        return True
    if not isinstance(body, dict):
        body = {}
    if body.get("confirm") is not True:
        handler._json(
            400,
            {
                "ok": False,
                "code": "confirm_required",
                "error": "update-tx actions require confirm: true in the JSON body",
            },
        )
        return True

    tx_id, action = segs[3], segs[4]
    target = segs[5] if len(segs) > 5 else None
    decided_by = str(caller.get("handle") or caller.get("name") or "human")
    try:
        tx = read_tx()
    except UpdateTxError as exc:
        handler._json(409, {"ok": False, "code": "tx_invalid", "error": str(exc)})
        return True
    if tx is None or str(tx.get("txId")) != tx_id:
        handler._json(404, {"ok": False, "code": "tx_not_found", "txId": tx_id})
        return True

    now_dt = _utc_now()
    try:
        result = _dispatch_action(tx, action, target, body, query, decided_by=decided_by, now=now_dt)
    except InvalidTransitionError as exc:
        handler._json(409, {"ok": False, "code": "invalid_transition", "error": str(exc)})
        return True
    except TransactionConflictError as exc:
        handler._json(409, {"ok": False, "code": "tx_conflict", "error": str(exc)})
        return True
    except SlotBindingsError as exc:
        handler._json(409, {"ok": False, "code": "slot_bind_failed", "error": str(exc)})
        return True
    except UpdateTxError as exc:
        handler._json(409, {"ok": False, "code": "tx_invalid", "error": str(exc)})
        return True
    if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], int):
        status, payload = result
        handler._json(status, payload)
        return True
    updated_tx, transitioned = result
    handler._json(
        200,
        {
            "ok": True,
            "action": action,
            "txId": tx_id,
            "tx": updated_tx,
            "transitioned": transitioned,
            "openConditionsRemaining": len(_open_conditions(updated_tx)),
        },
    )
    return True


def _fail(status: int, code: str, error: str, **extra: Any) -> tuple[int, dict[str, Any]]:
    payload: dict[str, Any] = {"ok": False, "code": code, "error": error}
    payload.update(extra)
    return status, payload


def _dispatch_action(
    tx: dict[str, Any],
    action: str,
    target: str | None,
    body: dict[str, Any],
    query: dict[str, Any] | None,
    *,
    decided_by: str,
    now: _datetime.datetime,
) -> Any:
    stage = str(tx.get("stage"))
    if action == "cancel":
        if stage != STAGE_GATE_BLOCKED:
            raise TransactionConflictError(
                f"cancel is only allowed from GATE_BLOCKED (current stage: {stage})"
            )
        updated = transition_tx(
            tx,
            STAGE_IDLE,
            now=now,
            fields={"cancelledAt": _iso(now), "cancelledBy": decided_by},
        )
        return updated, True

    if stage != STAGE_GATE_BLOCKED:
        raise TransactionConflictError(
            f"gate resolutions are only allowed from GATE_BLOCKED (current stage: {stage})"
        )

    gate = tx.get("gate") if isinstance(tx.get("gate"), dict) else {}
    conditions = gate.get("conditions") if isinstance(gate.get("conditions"), list) else []

    if action == "migrate":
        if not target:
            return _fail(400, "invalid_body", "migrate requires a condition id in the path")
        cond = next(
            (c for c in conditions if isinstance(c, dict) and c.get("id") == target and c.get("state") == "open"),
            None,
        )
        if cond is None:
            return _fail(404, "condition_not_found", f"no open condition {target!r}")
        if str(cond.get("class")) != "AUTO_MIGRATABLE":
            return _fail(
                409,
                "condition_not_migratable",
                f"condition {target!r} is class {cond.get('class')!r}, only AUTO_MIGRATABLE conditions migrate",
            )
        cond["state"] = "migration_requested"
        cond["migrationRequestedAt"] = _iso(now)
        cond["migrationRequestedBy"] = decided_by
        return _resolve_or_repreflight(tx, local_dir=None, now=now)

    if action == "quarantine":
        plugin_id = str(target or "").strip()
        if not is_valid_plugin_id(plugin_id):
            return _fail(400, "invalid_plugin_id", f"{plugin_id!r} is not a valid plugin id")
        affected = [
            c
            for c in conditions
            if isinstance(c, dict) and c.get("state") == "open" and c.get("pluginId") == plugin_id
        ]
        if not affected:
            return _fail(409, "no_open_conditions", f"plugin {plugin_id!r} has no open gate conditions")
        for cond in affected:
            cond["state"] = "resolved"
            cond["resolution"] = "quarantine"
            cond["resolvedAt"] = _iso(now)
            cond["resolvedBy"] = decided_by
        quarantined = [str(p) for p in (tx.get("quarantinedPlugins") or []) if isinstance(p, str)]
        if plugin_id not in quarantined:
            quarantined.append(plugin_id)
        tx["quarantinedPlugins"] = quarantined
        return _resolve_or_repreflight(tx, local_dir=None, now=now)

    if action == "graduate":
        plugin_id = str(target or "").strip()
        if not is_valid_plugin_id(plugin_id):
            return _fail(400, "invalid_plugin_id", f"{plugin_id!r} is not a valid plugin id")
        affected = [
            c
            for c in conditions
            if isinstance(c, dict)
            and c.get("state") == "open"
            and c.get("pluginId") == plugin_id
            and str(c.get("class")) == "GRADUATION_PENDING"
        ]
        if not affected:
            return _fail(
                409,
                "no_graduation_condition",
                f"plugin {plugin_id!r} has no open GRADUATION_PENDING condition",
            )
        partial = body.get("partial") in (True, 1, "1", "true")
        resolution = "graduate_partial" if partial else "graduate_full"
        for cond in affected:
            cond["state"] = "resolved"
            cond["resolution"] = resolution
            cond["resolvedAt"] = _iso(now)
            cond["resolvedBy"] = decided_by
            cond["graduation"] = {
                "mode": "partialAbsorb" if partial else "full",
                "partial": partial,
                "decidedAt": _iso(now),
                "decidedBy": decided_by,
            }
        return _resolve_or_repreflight(tx, local_dir=None, now=now)

    if action == "bind-slot":
        q = query if isinstance(query, dict) else {}

        def _param(name: str) -> str:
            value = body.get(name)
            if value is None:
                raw = q.get(name)
                if isinstance(raw, list) and raw:
                    value = raw[0]
                elif isinstance(raw, str):
                    value = raw
            return "" if value is None else str(value).strip()

        slot, owner = _param("slot"), _param("owner")
        if not _SLOT_NAME_RE.match(slot):
            return _fail(400, "invalid_bind_slot", f"{slot!r} is not a valid slot name")
        if not is_valid_plugin_id(owner):
            return _fail(400, "invalid_bind_slot", f"{owner!r} is not a valid plugin id")
        store = SlotBindingsStore(slot_bindings_path())
        store.bind_slot(slot, owner, bound_by="human")
        affected = [
            c
            for c in conditions
            if isinstance(c, dict)
            and c.get("state") == "open"
            and any(
                isinstance(a, dict)
                and str(a.get("api", "")).startswith(f"/api/updates/tx/{tx.get('txId')}/bind-slot?slot={slot}")
                for a in (c.get("actions") or [])
            )
        ]
        for cond in affected:
            cond["state"] = "resolved"
            cond["resolution"] = "slot_bound"
            cond["resolvedAt"] = _iso(now)
            cond["resolvedBy"] = decided_by
        updated, transitioned = _resolve_or_repreflight(tx, local_dir=None, now=now)
        return updated, transitioned

    return _fail(404, "unknown_update_tx_action", f"unknown action {action!r}")


def handle_update_tx_request(
    handler: Any,
    method: str,
    path: str,
    parts: list[str],
    query: dict[str, Any] | None = None,
    *,
    srv: Any = None,
) -> bool:
    """Thin route facade for ``/api/updates/tx/*`` (server.py delegates here).

    - ``GET  /api/updates/tx/status`` — current tx + gate + Action Card.
    - ``POST /api/updates/tx/<txId>/cancel``
    - ``POST /api/updates/tx/<txId>/migrate/<condId>``
    - ``POST /api/updates/tx/<txId>/quarantine/<pluginId>``
    - ``POST /api/updates/tx/<txId>/graduate/<pluginId>`` (body ``partial``)
    - ``POST /api/updates/tx/<txId>/bind-slot`` (body or query ``slot``/``owner``)

    Returns ``False`` for unrelated paths so the server's own routing
    continues. Every mutation is Human/CEO gated and requires ``confirm``.
    """
    segs = [str(p) for p in (parts or [])]
    if len(segs) < 3 or segs[:3] != ["api", "updates", "tx"]:
        return False
    method = str(method or "").upper()
    if method == "GET" and len(segs) == 4 and segs[3] == "status":
        return _handle_tx_status(handler, query, srv=srv)
    if method == "POST" and len(segs) in (5, 6) and segs[3] and segs[4]:
        return _handle_tx_action(handler, segs, query, srv=srv)
    return False