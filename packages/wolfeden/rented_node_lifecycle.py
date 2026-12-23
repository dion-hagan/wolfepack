"""Rented RTX 5090 inference pilot — node lifecycle, budget guardrails & teardown.

wp-1j5.8 (Phase 3, beads B5/B6/B7) of the $20 Rented 5090 Pilot
(``docs/specs/rented-5090-inference-pilot-spec.md`` §3.6 budget ledger &
three-layer cap, §3.7 health probe & circuit breaker, §5.2 telemetry;
seam memo ``docs/specs/inventory/wp-1j5-6-seam-reconciliation.md`` S4/S7/S10,
deltas D4/D7/D8).

Hard guarantees (this phase is HERMETIC):

* **Zero money, zero live pods, zero provider calls.** Every provider
  interaction goes through an injected ``provider_hook``. The built-in
  :class:`MockProviderHook` records intended calls for dry-runs and hermetic
  tests; nothing in this module opens a socket, spawns a process or reads a
  credential.
* **Fail-closed everywhere.** An unreadable ledger, a negative cost estimate,
  a missing hook method or a mid-teardown provider failure blocks dispatch and
  reports ``ok=False`` — the module never reports clean when it is not.
* **Stdlib only.** No third-party imports; ``server`` is never imported here
  (the HTTP handler receives it lazily as ``srv``, mirroring
  ``comms_tree_routes.py`` / ``channels_routes.py``).

Three-layer $20 enforcement (spec §3.6, @vesper sign-off L431, seam S10/D8):

1. **Layer 1 — CEO account step** (prepaid wallet exactly $20, auto-recharge
   OFF). Not code; owned by Dion at G0-D.
2. **Layer 2 — provider-side alarm/TTL** where the provider supports it
   (unverified, G0-A-4). Not code in this phase.
3. **Layer 3 — this module** (pilot-side): the client dispatch breaker halts
   at $18 (90% of the $20 hard cap), wall-clock TTL and 15-minute idle
   auto-kill trigger deterministic drain + teardown, and the pre-tested
   1-command teardown (``scripts/rented-5090-teardown.py``) chains
   breaker -> drain window -> stop/terminate -> token revoke ->
   zero-residual verification.

State machine (ledger ``state``; engine-swap drain shape, spec §3.6 L179):

    inactive -> active -> draining -> terminated
                  |            |
                  +--> tripped <-+   (breaker trip, teardown failure: alarmed)

Teardown is idempotent: once ``terminated``, further calls are no-ops that
report ``ok=True`` with skipped steps. A failed step parks the ledger in
``tripped`` (alarmed) with a full receipt — it never silently reports clean.

Ledger & telemetry storage (all under the configurable pilot state dir,
default ``~/.wolfepack/pilot``, env ``WOLFEPACK_PILOT_STATE_DIR``):

* ``rented-5090-pilot.json`` — atomic-write budget ledger with RFC ledger
  vocabulary (accrual/cap/breach/drain/teardown, seam D4) and an append-only
  audit trail.
* ``coop-telemetry.jsonl`` — metadata-only per-run attribution (seam S4/D7):
  strictly no prompts, responses, repo paths or secrets; forbidden keys and
  secret-looking values reject the record outright, unknown keys are stripped.
"""

from __future__ import annotations

import copy
import datetime
import json
import math
import os
import pathlib
import re
import threading
import time
from typing import Any, Callable, Mapping

# ---------------------------------------------------------------------------
# Defaults (spec §3.6 / §4.1 / §4.2; @vesper sign-off L431)
# ---------------------------------------------------------------------------

SCHEMA_VERSION = "rented_pilot_ledger.v1"
STATUS_SCHEMA_VERSION = "rented_pilot_status.v1"
TEARDOWN_SCHEMA_VERSION = "rented_pilot_teardown.v1"
TELEMETRY_SCHEMA_VERSION = "coop_telemetry.v1"

STATE_INACTIVE = "inactive"
STATE_ACTIVE = "active"
STATE_DRAINING = "draining"
STATE_TRIPPED = "tripped"
STATE_TERMINATED = "terminated"
VALID_STATES = (
    STATE_INACTIVE,
    STATE_ACTIVE,
    STATE_DRAINING,
    STATE_TRIPPED,
    STATE_TERMINATED,
)

#: Hard budget ceiling for the whole pilot (USD). Spec §3.6 / bead mission.
DEFAULT_HARD_CAP_USD = 20.0
#: Client-side dispatch breaker: halt NEW dispatches at 90% of the hard cap
#: ($18 of $20) so provider-billing lag can never breach $20 (spec R4).
DISPATCH_BREAKER_FRACTION = 0.9
DEFAULT_DISPATCH_BREAKER_USD = round(DEFAULT_HARD_CAP_USD * DISPATCH_BREAKER_FRACTION, 6)  # 18.0
#: Assumed community-cloud RTX 5090 hourly rate. Spec §4.1 band $0.69-0.89
#: (ASSUMPTION — verify live at gate G0-A before any real spend).
DEFAULT_HOURLY_RATE_USD = 0.69
#: Volume storage ~$0.10/GB-month (spec §4.1, RunPod-era assumption; verify G0-A).
DEFAULT_STORAGE_GB_RATE_USD = 0.10
#: Egress $0-0.10/GB; the pilot payload is tiny (spec §4.1). Verify at G0-A.
DEFAULT_EGRESS_GB_RATE_USD = 0.0
#: Wall-clock auto-stop: 4h burst budget (spec §4.2: $20 buys 22-29h total,
#: the TTL bounds a single session well inside the cap).
DEFAULT_WALL_CLOCK_TTL_SEC = 14400
#: Idle auto-kill: 15 minutes without a dispatch (spec §3.6 / @vesper L431).
DEFAULT_IDLE_KILL_SEC = 900
#: Engine-swap-parity drain window (``engine_swap.DEFAULT_DRAIN_TIMEOUT_S``).
DEFAULT_DRAIN_TIMEOUT_S = 120.0
#: Circuit-breaker defaults (seam S9: single-node case of the RFC handoff).
DEFAULT_BREAKER_FAILURE_THRESHOLD = 2
DEFAULT_BREAKER_COOLDOWN_SEC = 60.0
#: Fallback when the rented node is unhealthy: local-first routing means work
#: always returns to the local pool (spec §3.1 step 5, §3.7).
FALLBACK_ROUTE = "local-basalt"
SPILLOVER_REASON_UNHEALTHY = "rented_node_unhealthy"
SPILLOVER_REASON_BUDGET = "rented_budget_exhausted"
SPILLOVER_REASON_CAP = "rented_basalt_cap_reached"

DEFAULT_NODE_ID = "rented-5090-p0"
DEFAULT_PROVIDER = "runpod"

LEDGER_FILENAME = "rented-5090-pilot.json"
TELEMETRY_FILENAME = "coop-telemetry.jsonl"
DEFAULT_STATE_DIR_ENV = "WOLFEPACK_PILOT_STATE_DIR"

#: Storage billing month for per-second proration (30-day month assumption).
SECONDS_PER_GB_MONTH = 30 * 24 * 3600

# Watchdog / dispatch reason codes (stable strings; safe to log).
REASON_STATE_NOT_ACTIVE = "state_not_active"
REASON_BREAKER_WOULD_REACH = "dispatch_breaker_would_reach"
REASON_HARD_CAP_WOULD_BREACH = "hard_cap_would_breach"
REASON_WALL_CLOCK_TTL = "wall_clock_ttl_exceeded"
REASON_IDLE_KILL = "idle_kill_sec_exceeded"
REASON_CIRCUIT_OPEN = "circuit_breaker_open"
REASON_INVALID_COST = "invalid_est_cost"
REASON_LEDGER_UNREADABLE = "ledger_unreadable"
TRIGGER_BUDGET = "dispatch_breaker_usd_reached"
TRIGGER_TTL = "wall_clock_ttl_exceeded"
TRIGGER_IDLE = "idle_kill_sec_exceeded"


class PilotLifecycleError(RuntimeError):
    """Raised when a guarded operation cannot proceed safely (fail-closed)."""


class PilotLedgerError(PilotLifecycleError):
    """The on-disk ledger is missing-unreadable/corrupt; treat budget as unknown."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

_UTC = datetime.timezone.utc


def utc_now_iso(epoch: float | None = None) -> str:
    """ISO-8601 UTC ``...Z`` timestamp (ledger/audit/telemetry convention)."""
    ts = time.time() if epoch is None else float(epoch)
    return (
        datetime.datetime.fromtimestamp(ts, tz=_UTC)
        .strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def default_state_dir() -> pathlib.Path:
    """Pilot state dir: ``WOLFEPACK_PILOT_STATE_DIR`` or ``~/.wolfepack/pilot``.

    Resolved at call time (never cached at import) so tests can redirect it
    into a ``tempfile`` sandbox without touching live ``~/.wolfepack``.
    """
    raw = os.environ.get(DEFAULT_STATE_DIR_ENV, "").strip()
    if raw:
        return pathlib.Path(raw).expanduser()
    return pathlib.Path.home() / ".wolfepack" / "pilot"


def default_ledger_path(state_dir: Any = None) -> pathlib.Path:
    """``<state_dir>/rented-5090-pilot.json`` (state_dir default resolved above)."""
    base = pathlib.Path(state_dir) if state_dir is not None else default_state_dir()
    return base / LEDGER_FILENAME


def default_telemetry_path(state_dir: Any = None) -> pathlib.Path:
    """``<state_dir>/coop-telemetry.jsonl``."""
    base = pathlib.Path(state_dir) if state_dir is not None else default_state_dir()
    return base / TELEMETRY_FILENAME


def _finite_number(value: Any, name: str, *, lo: float = 0.0) -> float:
    """Coerce ``value`` to a finite float >= ``lo`` or raise ``ValueError``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    try:
        num = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} out of float range") from exc
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite")
    if num < lo:
        raise ValueError(f"{name} must be >= {lo}")
    return num


def _atomic_write_json(path: pathlib.Path, data: Mapping[str, Any]) -> None:
    """Write ``data`` to ``path`` atomically (tmp file + ``os.replace``).

    Mirrors ``engine_swap._atomic_write_json``: a crash mid-write can never
    leave a half-written budget ledger behind.
    """
    tmp: pathlib.Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False, default=str)
            fh.write("\n")
        os.replace(tmp, path)
    except (OSError, ValueError, TypeError) as exc:
        if tmp is not None:
            try:
                tmp.unlink()
            except OSError:
                pass
        raise PilotLedgerError(f"cannot write ledger {path}: {exc}") from exc


def _read_json_dict(path: pathlib.Path) -> dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise PilotLedgerError(f"ledger unreadable at {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PilotLedgerError(f"ledger at {path} is not a JSON object")
    return data


# ---------------------------------------------------------------------------
# Provider hook interface (duck-typed; the ONLY provider seam in this module)
# ---------------------------------------------------------------------------


class MockProviderHook:
    """Recording provider hook for dry-runs and hermetic tests.

    Implements the full :class:`ProviderHook` surface with zero external side
    effects: every call is appended to ``self.calls`` as
    ``(method, kwargs)`` and answered from configurable outcomes. ``fail_on``
    names methods that should return ``{"ok": False, ...}`` so tests can prove
    the teardown alarm path; ``residual`` names resources
    ``list_residual()`` should report (default: none — a clean provider).
    """

    def __init__(self, *, fail_on: tuple[str, ...] = (), residual: tuple[str, ...] = ()):
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail_on = frozenset(fail_on)
        self.residual = tuple(residual)

    # -- recorded call bookkeeping -----------------------------------------

    def _record(self, method: str, kwargs: Mapping[str, Any]) -> bool:
        self.calls.append((method, dict(kwargs)))
        return method not in self.fail_on

    def methods_called(self) -> list[str]:
        return [name for name, _ in self.calls]

    def all_dry_run(self) -> bool:
        """True when every recorded call carried ``dry_run=True``."""
        return bool(self.calls) and all(kwargs.get("dry_run") is True for _, kwargs in self.calls)

    # -- ProviderHook surface ------------------------------------------------

    def drain(self, *, timeout_s: float = DEFAULT_DRAIN_TIMEOUT_S, dry_run: bool = True) -> dict:
        ok = self._record("drain", {"timeout_s": timeout_s, "dry_run": dry_run})
        return {"ok": ok, "detail": "mock drain window complete" if ok else "mock drain failed"}

    def stop_pod(self, *, dry_run: bool = True) -> dict:
        ok = self._record("stop_pod", {"dry_run": dry_run})
        return {"ok": ok, "detail": "mock pod stopped (GPU billing halted)" if ok else "mock stop failed"}

    def terminate_pod(self, *, dry_run: bool = True) -> dict:
        ok = self._record("terminate_pod", {"dry_run": dry_run})
        return {"ok": ok, "detail": "mock pod terminated" if ok else "mock terminate failed"}

    def revoke_token(self, *, dry_run: bool = True) -> dict:
        ok = self._record("revoke_token", {"dry_run": dry_run})
        return {"ok": ok, "detail": "mock data-plane token revoked" if ok else "mock revoke failed"}

    def list_residual(self, *, dry_run: bool = True) -> dict:
        self._record("list_residual", {"dry_run": dry_run})
        return {"ok": True, "residual": list(self.residual), "detail": "mock residual scan"}


# ProviderHook protocol (documented, duck-typed — no runtime enforcement):
#
#   drain(timeout_s: float, *, dry_run: bool) -> {"ok": bool, "detail": str}
#       Open the circuit provider-side and let in-flight work finish inside
#       ``timeout_s`` (engine-swap drain window parity, spec §3.6).
#   stop_pod(*, dry_run: bool) -> {"ok": bool, "detail": str}
#       Stop the pod: GPU billing halts (CP-STOP semantics, inventory).
#   terminate_pod(*, dry_run: bool) -> {"ok": bool, "detail": str}
#       Terminate the pod: everything released.
#   revoke_token(*, dry_run: bool) -> {"ok": bool, "detail": str}
#       Rotate/invalidate the pilot data-plane key (spec §3.6 teardown list).
#   list_residual(*, dry_run: bool) -> {"ok": bool, "residual": [str], "detail": str}
#       Enumerate residual pods/volumes; teardown requires an EMPTY list to
#       report zero-residual clean.
#
# Any hook may return a bare ``bool`` instead of a dict (``True`` = ok);
# a missing method is a hard failure (fail-closed, never silent).


# ---------------------------------------------------------------------------
# Budget ledger
# ---------------------------------------------------------------------------


class PilotBudgetLedger:
    """Atomic local budget ledger for the rented 5090 pilot (spec §3.6).

    Persistence: ``<state_dir>/rented-5090-pilot.json``, atomic writes under
    an in-process lock. Clock is injectable (``clock``) and every public
    method accepts an explicit ``now_ts`` so tests are fully deterministic.

    The ledger tracks the RFC-vocabulary fields (seam D4): accrual, cap,
    breach, drain, teardown — with the pilot field names as primary keys::

        node_id, provider, state,
        hard_cap_usd, dispatch_breaker_usd, hourly_rate_usd,
        storage_gb_rate, egress_gb_rate,
        accrued_gpu_usd, accrued_storage_usd, accrued_egress_usd,
        total_estimated_usd, started_at, last_active_at,
        wall_clock_ttl_sec, idle_kill_sec, rows[], audit_events[]
    """

    def __init__(
        self,
        *,
        state_dir: Any = None,
        ledger_path: Any = None,
        clock: Callable[[], float] = time.time,
        node_id: str = DEFAULT_NODE_ID,
        provider: str = DEFAULT_PROVIDER,
        hard_cap_usd: float = DEFAULT_HARD_CAP_USD,
        dispatch_breaker_usd: float | None = None,
        hourly_rate_usd: float = DEFAULT_HOURLY_RATE_USD,
        storage_gb_rate: float = DEFAULT_STORAGE_GB_RATE_USD,
        egress_gb_rate: float = DEFAULT_EGRESS_GB_RATE_USD,
        wall_clock_ttl_sec: float = DEFAULT_WALL_CLOCK_TTL_SEC,
        idle_kill_sec: float = DEFAULT_IDLE_KILL_SEC,
    ) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        if ledger_path is not None:
            self._path = pathlib.Path(ledger_path)
        else:
            self._path = default_ledger_path(state_dir)
        self._node_id = str(node_id)
        self._provider = str(provider)
        self._overrides: dict[str, Any] = {
            "hard_cap_usd": float(hard_cap_usd),
            "hourly_rate_usd": float(hourly_rate_usd),
            "storage_gb_rate": float(storage_gb_rate),
            "egress_gb_rate": float(egress_gb_rate),
            "wall_clock_ttl_sec": float(wall_clock_ttl_sec),
            "idle_kill_sec": float(idle_kill_sec),
        }
        if dispatch_breaker_usd is not None:
            self._overrides["dispatch_breaker_usd"] = float(dispatch_breaker_usd)
        self._breaker_audited = False
        self._teardown_lock = threading.Lock()
        self._data = self._default_data()
        self.reload()

    # -- paths & identity ----------------------------------------------------

    @property
    def path(self) -> pathlib.Path:
        return self._path

    @property
    def node_id(self) -> str:
        return self._node_id

    @property
    def provider(self) -> str:
        return self._provider

    def _default_data(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "node_id": self._node_id,
            "provider": self._provider,
            "state": STATE_INACTIVE,
            "hard_cap_usd": DEFAULT_HARD_CAP_USD,
            "dispatch_breaker_usd": DEFAULT_DISPATCH_BREAKER_USD,
            "hourly_rate_usd": DEFAULT_HOURLY_RATE_USD,
            "storage_gb_rate": DEFAULT_STORAGE_GB_RATE_USD,
            "egress_gb_rate": DEFAULT_EGRESS_GB_RATE_USD,
            "wall_clock_ttl_sec": DEFAULT_WALL_CLOCK_TTL_SEC,
            "idle_kill_sec": DEFAULT_IDLE_KILL_SEC,
            "started_at": None,
            "last_active_at": None,
            "accrued_gpu_usd": 0.0,
            "accrued_storage_usd": 0.0,
            "accrued_egress_usd": 0.0,
            "total_estimated_usd": 0.0,
            "storage_gb": 0.0,
            "egress_gb": 0.0,
            "rows": [],
            "audit_events": [],
        }

    # -- persistence ----------------------------------------------------------

    def reload(self) -> None:
        """Re-read the ledger file (defaults + overrides when absent).

        Raises :class:`PilotLedgerError` when the file exists but cannot be
        parsed — callers that must not crash (``can_dispatch``, watchdog,
        status endpoint) catch it and fail closed.
        """
        with self._lock:
            on_disk = _read_json_dict(self._path)
            data = self._default_data()
            if on_disk:
                for key in data:
                    if key in on_disk:
                        data[key] = on_disk[key]
                # Identity is constructor-owned; never trust a tampered file.
                data["node_id"] = self._node_id
                data["provider"] = self._provider
            for key, value in self._overrides.items():
                if key not in on_disk:
                    data[key] = value
            # Validate numerics fail-closed: any persisted non-numeric, bool,
            # negative, NaN/inf, or <=0 cap raises PilotLedgerError rather than
            # silently resetting accrued spend to $0.00. Defaults apply ONLY
            # when a key is absent from disk.
            for key in (
                "hard_cap_usd", "dispatch_breaker_usd", "hourly_rate_usd",
                "storage_gb_rate", "egress_gb_rate", "wall_clock_ttl_sec",
                "idle_kill_sec", "accrued_gpu_usd", "accrued_storage_usd",
                "accrued_egress_usd", "total_estimated_usd",
            ):
                if key in on_disk:
                    try:
                        data[key] = _finite_number(on_disk[key], key, lo=0.0)
                    except ValueError as exc:
                        raise PilotLedgerError(
                            f"tampered/invalid persisted numeric field {key!r}: {exc}"
                        ) from exc
                else:
                    try:
                        data[key] = _finite_number(data[key], key, lo=0.0)
                    except ValueError:
                        data[key] = self._default_data()[key]
            if data["hard_cap_usd"] <= 0.0:
                raise PilotLedgerError("persisted hard_cap_usd must be > 0")
            if data["dispatch_breaker_usd"] <= 0.0:
                raise PilotLedgerError("persisted dispatch_breaker_usd must be > 0")
            for key in ("rows", "audit_events"):
                if not isinstance(data[key], list):
                    data[key] = []
            if data.get("state") not in VALID_STATES:
                data["state"] = STATE_INACTIVE
            # When active, started_at and last_active_at MUST be valid finite
            # timestamps so TTL and 15m idle auto-kill clocks cannot be silently
            # disabled by editing timestamps to null or junk strings.
            if data["state"] == STATE_ACTIVE:
                for clk_key in ("started_at", "last_active_at"):
                    val = data.get(clk_key)
                    try:
                        if isinstance(val, bool) or not isinstance(val, (int, float)):
                            raise ValueError("not numeric")
                        clk_num = float(val)
                        if not math.isfinite(clk_num):
                            raise ValueError("not finite")
                    except (OverflowError, ValueError, TypeError) as exc:
                        raise PilotLedgerError(
                            f"active ledger has invalid {clk_key!r} timestamp"
                        ) from exc
            data["total_estimated_usd"] = (
                data["accrued_gpu_usd"] + data["accrued_storage_usd"] + data["accrued_egress_usd"]
            )
            self._data = data

    def persist(self) -> None:
        """Atomically write the current ledger (caller holds no assumption)."""
        with self._lock:
            _atomic_write_json(self._path, self._data)

    def _now(self, now_ts: float | None) -> float:
        return self._clock() if now_ts is None else float(now_ts)

    def _audit(self, kind: str, detail: Any = None, *, now_ts: float | None = None) -> dict:
        """Append one append-only audit event (RFC vocabulary, seam D4)."""
        event = {
            "ts": utc_now_iso(self._now(now_ts)),
            "epoch": self._now(now_ts),
            "kind": kind,
            "detail": detail if detail is not None else {},
        }
        self._data["audit_events"].append(event)
        return event

    # -- lifecycle -------------------------------------------------------------

    def activate(self, now_ts: float | None = None) -> bool:
        """``inactive -> active``: start the wall clock and the idle timer.

        Idempotent while already ``active``; refuses (``False``) from
        ``draining``/``tripped``/``terminated`` — a torn-down or alarmed node
        never silently reactivates.
        """
        now = self._now(now_ts)
        with self._lock:
            state = self._data["state"]
            if state == STATE_ACTIVE:
                return True
            if state != STATE_INACTIVE:
                return False
            self._validate_config()
            self._data["state"] = STATE_ACTIVE
            self._data["started_at"] = now
            self._data["last_active_at"] = now
            self._audit("activate", {"state": STATE_ACTIVE}, now_ts=now)
            self.persist()
            return True

    def _validate_config(self) -> None:
        cap = self._data["hard_cap_usd"]
        breaker = self._data["dispatch_breaker_usd"]
        if cap <= 0:
            raise PilotLifecycleError("hard_cap_usd must be > 0")
        if breaker > cap:
            raise PilotLifecycleError(
                f"dispatch_breaker_usd ({breaker}) must not exceed hard_cap_usd ({cap})"
            )

    def begin_drain(self, reasons: list[str] | tuple[str, ...], now_ts: float | None = None) -> bool:
        """``active|tripped -> draining``: open the circuit to new dispatches.

        Idempotent while already draining; a no-op ``False`` from
        ``terminated``. The provider-side work-drain window runs inside
        :meth:`teardown` (engine-swap shape, spec §3.6).
        """
        now = self._now(now_ts)
        with self._lock:
            state = self._data["state"]
            if state == STATE_DRAINING:
                return True
            if state == STATE_TERMINATED:
                return False
            self._data["state"] = STATE_DRAINING
            self._audit(
                "drain",
                {"reasons": list(reasons), "from_state": state},
                now_ts=now,
            )
            self.persist()
            return True

    def mark_terminated(self, *, receipt: Mapping[str, Any] | None = None,
                        now_ts: float | None = None) -> None:
        """``-> terminated``: close the ledger with the final accrual."""
        now = self._now(now_ts)
        with self._lock:
            self._data["state"] = STATE_TERMINATED
            self._audit(
                "teardown_complete",
                {
                    "final_totals": self.final_totals(),
                    "receipt_ok": bool(receipt.get("ok")) if receipt else None,
                    "receipt": _public_receipt(receipt) if receipt else None,
                },
                now_ts=now,
            )
            self.persist()

    def mark_alarmed(self, detail: Mapping[str, Any], now_ts: float | None = None) -> None:
        """Park in ``tripped`` after a teardown failure — never silently clean."""
        now = self._now(now_ts)
        with self._lock:
            self._data["state"] = STATE_TRIPPED
            self._audit("teardown_failed", dict(detail), now_ts=now)
            self.persist()

    # -- accrual -----------------------------------------------------------------

    def _recompute_total(self) -> None:
        self._data["total_estimated_usd"] = round(
            self._data["accrued_gpu_usd"]
            + self._data["accrued_storage_usd"]
            + self._data["accrued_egress_usd"],
            10,
        )

    def accrue_gpu(self, seconds: float, now_ts: float | None = None) -> float:
        """Accrue GPU time at ``hourly_rate_usd``; returns the new total."""
        secs = _finite_number(seconds, "gpu seconds")
        now = self._now(now_ts)
        with self._lock:
            cost = secs * self._data["hourly_rate_usd"] / 3600.0
            self._data["accrued_gpu_usd"] = round(self._data["accrued_gpu_usd"] + cost, 10)
            self._recompute_total()
            crossed = self._check_threshold_crossing(now)
            self._audit(
                "accrual",
                {"component": "gpu", "seconds": secs, "usd": round(cost, 10),
                 "total_usd": self._data["total_estimated_usd"], "crossed_breaker": crossed},
                now_ts=now,
            )
            self.persist()
            return self._data["total_estimated_usd"]

    def accrue_storage(self, gb: float, seconds: float, now_ts: float | None = None) -> float:
        """Accrue volume storage: ``gb * storage_gb_rate * seconds / month``."""
        size = _finite_number(gb, "storage gb")
        secs = _finite_number(seconds, "storage seconds")
        now = self._now(now_ts)
        with self._lock:
            cost = size * self._data["storage_gb_rate"] * (secs / SECONDS_PER_GB_MONTH)
            self._data["accrued_storage_usd"] = round(self._data["accrued_storage_usd"] + cost, 10)
            self._data["storage_gb"] = round(self._data.get("storage_gb", 0.0) + size, 10)
            self._recompute_total()
            crossed = self._check_threshold_crossing(now)
            self._audit(
                "accrual",
                {"component": "storage", "gb": size, "seconds": secs,
                 "usd": round(cost, 10), "total_usd": self._data["total_estimated_usd"],
                 "crossed_breaker": crossed},
                now_ts=now,
            )
            self.persist()
            return self._data["total_estimated_usd"]

    def accrue_egress(self, gb: float, now_ts: float | None = None) -> float:
        """Accrue egress: ``gb * egress_gb_rate`` (default rate 0.0, verify G0-A)."""
        size = _finite_number(gb, "egress gb")
        now = self._now(now_ts)
        with self._lock:
            cost = size * self._data["egress_gb_rate"]
            self._data["accrued_egress_usd"] = round(self._data["accrued_egress_usd"] + cost, 10)
            self._data["egress_gb"] = round(self._data.get("egress_gb", 0.0) + size, 10)
            self._recompute_total()
            crossed = self._check_threshold_crossing(now)
            self._audit(
                "accrual",
                {"component": "egress", "gb": size, "usd": round(cost, 10),
                 "total_usd": self._data["total_estimated_usd"], "crossed_breaker": crossed},
                now_ts=now,
            )
            self.persist()
            return self._data["total_estimated_usd"]

    def _check_threshold_crossing(self, now: float) -> bool:
        """Flag (and audit once per process) the first crossing of the breaker."""
        breaker = self._data["dispatch_breaker_usd"]
        total = self._data["total_estimated_usd"]
        crossed = total >= breaker
        if crossed and not self._breaker_audited:
            self._breaker_audited = True
            self._audit(
                "breach_threshold_crossed",
                {"total_usd": total, "dispatch_breaker_usd": breaker,
                 "hard_cap_usd": self._data["hard_cap_usd"]},
                now_ts=now,
            )
        return crossed

    # -- dispatch gating (layer 3, enforcement line (a)) --------------------------

    def touch(self, now_ts: float | None = None) -> None:
        """Mark activity now (resets the idle-kill timer). No audit event.

        Persists immediately: ``can_dispatch``/``evaluate_watchdog`` reload
        from disk on every call, so an unpersisted heartbeat would be lost.
        """
        now = self._now(now_ts)
        with self._lock:
            self._data["last_active_at"] = now
            self.persist()

    def record_dispatch(self, est_cost_usd: float, *, task_id: str | None = None,
                        project_id: str | None = None, run_id: str | None = None,
                        now_ts: float | None = None) -> dict:
        """Append one attribution row (RFC ledger vocabulary: ``accrual``).

        Recording does NOT gate: the dispatcher must call :meth:`can_dispatch`
        first. Rows are the per-project/per-run audit trail (spec §3.3/§3.6).
        """
        cost = _finite_number(est_cost_usd, "est_cost_usd")
        now = self._now(now_ts)
        with self._lock:
            row = {
                "ts": utc_now_iso(now),
                "epoch": now,
                "kind": "accrual",
                "node_id": self._node_id,
                "task_id": task_id,
                "project_id": project_id,
                "run_id": run_id,
                "est_cost_usd": round(cost, 10),
            }
            self._data["rows"].append(row)
            self._data["last_active_at"] = now
            self._audit("dispatch_recorded", {"task_id": task_id, "est_cost_usd": round(cost, 10)},
                        now_ts=now)
            self.persist()
            return row

    def can_dispatch(self, est_cost_usd: float = 0.0, *, now_ts: float | None = None,
                     breaker: "HealthCircuitBreaker | None" = None) -> dict:
        """Fail-closed dispatch gate (enforcement line (a), spec §3.6).

        Blocked when ANY of:

        * the ledger is unreadable/corrupt (``ledger_unreadable``),
        * ``state != active``,
        * ``total_estimated_usd + est_cost_usd >= dispatch_breaker_usd``
          ($18 = 90% of the $20 cap; the breaker is clamped to the hard cap
          so a tampered ledger cannot widen it),
        * ``total_estimated_usd + est_cost_usd >= hard_cap_usd`` (backstop),
        * wall-clock TTL exceeded (``now - started_at >= wall_clock_ttl_sec``),
        * idle timeout (``now - last_active_at >= idle_kill_sec``),
        * the health circuit breaker is open (optional ``breaker`` argument),
        * ``est_cost_usd`` is not a finite non-negative number.
        """
        now = self._now(now_ts)
        result: dict[str, Any] = {
            "allowed": False,
            "reasons": [],
            "est_cost_usd": None,
            "total_estimated_usd": None,
            "projected_total_usd": None,
            "dispatch_breaker_usd": None,
            "hard_cap_usd": None,
            "state": None,
        }
        try:
            with self._lock:
                try:
                    self.reload()
                except PilotLedgerError:
                    result["reasons"].append(REASON_LEDGER_UNREADABLE)
                    return result
                data = self._data
                result["state"] = data["state"]
                result["dispatch_breaker_usd"] = data["dispatch_breaker_usd"]
                result["hard_cap_usd"] = data["hard_cap_usd"]
                result["total_estimated_usd"] = data["total_estimated_usd"]

                try:
                    est = _finite_number(est_cost_usd, "est_cost_usd")
                except ValueError:
                    result["reasons"].append(REASON_INVALID_COST)
                    return result
                result["est_cost_usd"] = est
                result["projected_total_usd"] = round(data["total_estimated_usd"] + est, 10)

                if data["state"] != STATE_ACTIVE:
                    result["reasons"].append(REASON_STATE_NOT_ACTIVE)

                # Tamper-resistant: never honour a breaker above the hard cap.
                effective_breaker = min(
                    data["dispatch_breaker_usd"], data["hard_cap_usd"]
                )
                projected = data["total_estimated_usd"] + est
                if projected >= effective_breaker:
                    result["reasons"].append(REASON_BREAKER_WOULD_REACH)
                if projected >= data["hard_cap_usd"]:
                    result["reasons"].append(REASON_HARD_CAP_WOULD_BREACH)

                started = data.get("started_at")
                if (
                    isinstance(started, (int, float))
                    and data["wall_clock_ttl_sec"] > 0
                    and (now - float(started)) >= data["wall_clock_ttl_sec"]
                ):
                    result["reasons"].append(REASON_WALL_CLOCK_TTL)

                last_active = data.get("last_active_at")
                if (
                    isinstance(last_active, (int, float))
                    and data["idle_kill_sec"] > 0
                    and (now - float(last_active)) >= data["idle_kill_sec"]
                ):
                    result["reasons"].append(REASON_IDLE_KILL)

                if breaker is not None and breaker.is_open(now):
                    result["reasons"].append(REASON_CIRCUIT_OPEN)

            result["allowed"] = not result["reasons"]
            return result
        except PilotLedgerError:
            result["reasons"].append(REASON_LEDGER_UNREADABLE)
            result["allowed"] = False
            return result

    # -- watchdog (enforcement line (b)) ------------------------------------------

    def evaluate_watchdog(self, now_ts: float | None = None) -> dict:
        """Deterministic auto-stop evaluation (no side effects).

        Trips on exactly three triggers (spec §3.6, @vesper L431 layer 2/3):

        * ``dispatch_breaker_usd_reached`` — ``total_estimated_usd >= $18``,
        * ``wall_clock_ttl_exceeded`` — ``now - started_at >= wall_clock_ttl_sec``,
        * ``idle_kill_sec_exceeded`` — ``now - last_active_at >= idle_kill_sec``.

        ``tripped`` is True only when a trigger fires AND the ledger is still
        ``active`` (``draining``/``tripped``/``terminated`` are already being
        handled; re-evaluation is idempotent). ``actions`` says what the
        enforcement step must run: ``["drain", "teardown"]`` or ``[]``.
        """
        now = self._now(now_ts)
        with self._lock:
            try:
                self.reload()
            except PilotLedgerError:
                return {
                    "tripped": False,
                    "reasons": [REASON_LEDGER_UNREADABLE],
                    "actions": [],
                    "state": None,
                    "now_ts": now,
                    "total_estimated_usd": None,
                    "dispatch_breaker_usd": None,
                    "unreadable": True,
                }
            data = self._data
            reasons: list[str] = []
            total = data["total_estimated_usd"]
            if data["dispatch_breaker_usd"] > 0 and total >= data["dispatch_breaker_usd"]:
                reasons.append(TRIGGER_BUDGET)
            started = data.get("started_at")
            if (
                isinstance(started, (int, float))
                and data["wall_clock_ttl_sec"] > 0
                and (now - float(started)) >= data["wall_clock_ttl_sec"]
            ):
                reasons.append(TRIGGER_TTL)
            last_active = data.get("last_active_at")
            if (
                isinstance(last_active, (int, float))
                and data["idle_kill_sec"] > 0
                and (now - float(last_active)) >= data["idle_kill_sec"]
            ):
                reasons.append(TRIGGER_IDLE)
            state = data["state"]
            tripped = bool(reasons) and state == STATE_ACTIVE
            return {
                "tripped": tripped,
                "reasons": reasons,
                "actions": ["drain", "teardown"] if tripped else [],
                "state": state,
                "now_ts": now,
                "total_estimated_usd": total,
                "dispatch_breaker_usd": data["dispatch_breaker_usd"],
                "hard_cap_usd": data["hard_cap_usd"],
                "started_at": started,
                "last_active_at": last_active,
                "wall_clock_elapsed_sec": (now - float(started)) if isinstance(started, (int, float)) else None,
                "idle_elapsed_sec": (now - float(last_active)) if isinstance(last_active, (int, float)) else None,
                "unreadable": False,
            }

    def enforce_watchdog(self, now_ts: float | None = None, *,
                         provider_hook: Any = None,
                         dry_run: bool = True) -> dict:
        """Apply the watchdog: drain, then teardown, when tripped.

        Also completes a ``draining`` ledger whose teardown was interrupted
        (crash recovery): ``draining`` always proceeds to teardown even when
        :meth:`evaluate_watchdog` reports no fresh trigger.

        ``dry_run=True`` (default) simulates the whole chain — decision,
        drain-window and teardown sequence against the hook (or the built-in
        mock) — with ZERO ledger-state mutation: the state stays as it was
        and the receipt lands in the audit trail as ``teardown_dry_run``.

        ``dry_run=False`` requires a real ``provider_hook`` — with none it
        raises :class:`PilotLifecycleError` (fail-closed; this phase makes no
        live provider calls on its own).
        """
        decision = self.evaluate_watchdog(now_ts)
        if decision.get("unreadable"):
            raise PilotLedgerError("cannot enforce watchdog: ledger unreadable")
        with self._lock:
            state = self._data["state"]
        if state == STATE_TERMINATED:
            return {"action": "none", "decision": decision, "receipt": None}
        if not decision["tripped"] and state != STATE_DRAINING:
            return {"action": "none", "decision": decision, "receipt": None}
        reasons = list(decision["reasons"]) or ["drain_in_progress_recovery"]
        if dry_run:
            # Simulation only: no begin_drain, no state mutation. The receipt
            # is audited as ``teardown_dry_run`` by the teardown itself.
            receipt = self.teardown(
                provider_hook,
                dry_run=True,
                now_ts=now_ts,
                reason="watchdog:" + ",".join(reasons),
            )
            return {"action": "drain_teardown", "decision": decision,
                    "receipt": receipt, "state_mutated": False}
        if provider_hook is None:
            # Fail-closed BEFORE any state mutation: a live enforcement never
            # starts a drain it cannot finish.
            raise PilotLifecycleError(
                "enforce_watchdog(dry_run=False) requires a provider_hook; "
                "this phase makes no live provider calls on its own"
            )
        self.begin_drain(reasons, now_ts=now_ts)
        receipt = self.teardown(
            provider_hook,
            dry_run=False,
            now_ts=now_ts,
            reason="watchdog:" + ",".join(reasons),
        )
        return {"action": "drain_teardown", "decision": decision,
                "receipt": receipt, "state_mutated": True}

    # -- teardown (enforcement line (c)) ---------------------------------------------

    def teardown(self, provider_hook: Any = None, *, dry_run: bool = True,
                 now_ts: float | None = None, reason: str | None = None) -> dict:
        """Pre-tested 1-command teardown state machine (spec §3.6 kill switch).

        Sequence (fail-fast, never silent)::

            drain -> stop_pod -> terminate_pod -> revoke_token
                  -> verify_zero_residual -> terminated

        * ``dry_run=True`` (default): the FULL state machine runs against the
          hook (or the built-in :class:`MockProviderHook` when none is
          injected) with ``dry_run=True`` on every hook call — zero external
          side effects. The ledger ``state`` is left unchanged; the receipt is
          appended to the audit trail as ``teardown_dry_run``.
        * ``dry_run=False``: requires a real ``provider_hook`` (``None``
          raises :class:`PilotLifecycleError` — fail-closed, no live calls
          from this module). On success the ledger moves to ``terminated``
          with the final accrual closed; on ANY step failure the ledger moves
          to ``tripped`` (alarmed) with ``ok=False`` and the failed step named.
        * Already ``terminated``: idempotent no-op receipt (``ok=True``,
          steps skipped).

        Concurrent calls serialize on a dedicated teardown guard: a second
        caller that arrives mid-run sees ``terminated`` and gets the
        idempotent receipt instead of double-tearing-down.
        """
        with self._teardown_lock:
            return self._teardown_impl(provider_hook, dry_run=dry_run,
                                       now_ts=now_ts, reason=reason)

    def _teardown_impl(self, provider_hook: Any, *, dry_run: bool,
                       now_ts: float | None, reason: str | None) -> dict:
        now = self._now(now_ts)
        if provider_hook is None and not dry_run:
            raise PilotLifecycleError(
                "teardown(dry_run=False) requires a provider_hook; "
                "this phase makes no live provider calls on its own"
            )
        if provider_hook is None:
            provider_hook = MockProviderHook()

        with self._lock:
            state = self._data["state"]
            if state == STATE_TERMINATED:
                receipt = _empty_receipt(
                    node_id=self._node_id, dry_run=dry_run, reason=reason, now=now,
                    skipped=True,
                )
                self._audit("teardown_already_terminated", {"receipt": _public_receipt(receipt)},
                            now_ts=now)
                self.persist()
                return receipt
            steps: list[dict] = []
            ok = True
            failed_step: str | None = None
            residual: list[str] = []

            def _run_step(name: str, call: Callable[..., Any]) -> dict:
                nonlocal ok, failed_step
                if not ok:
                    step = {"step": name, "status": "skipped", "detail": "prior step failed",
                            "dry_run": dry_run}
                    steps.append(step)
                    return step
                try:
                    raw = call()
                except Exception as exc:  # a raising hook is a failed step, never silence
                    raw = {"ok": False, "detail": f"{type(exc).__name__}: {exc}"}
                step_ok, detail, step_residual = _normalise_hook_result(raw)
                step = {
                    "step": name,
                    "status": "ok" if step_ok else "failed",
                    "detail": detail,
                    "dry_run": dry_run,
                }
                if name == "verify_zero_residual":
                    step["residual"] = step_residual
                steps.append(step)
                if not step_ok:
                    ok = False
                    failed_step = name
                return step

            _run_step("drain", lambda: provider_hook.drain(
                timeout_s=DEFAULT_DRAIN_TIMEOUT_S, dry_run=dry_run))
            _run_step("stop_pod", lambda: provider_hook.stop_pod(dry_run=dry_run))
            _run_step("terminate_pod", lambda: provider_hook.terminate_pod(dry_run=dry_run))
            _run_step("revoke_token", lambda: provider_hook.revoke_token(dry_run=dry_run))
            residual_raw = _run_step(
                "verify_zero_residual",
                lambda: provider_hook.list_residual(dry_run=dry_run),
            )
            residual = list(residual_raw.get("residual") or []) if isinstance(residual_raw, dict) else []
            residual_verified = ok and not residual

        receipt = {
            "schema_version": TEARDOWN_SCHEMA_VERSION,
            "node_id": self._node_id,
            "dry_run": bool(dry_run),
            "reason": reason,
            "started_at": utc_now_iso(now),
            "finished_at": utc_now_iso(self._clock()),
            "steps": steps,
            "residual": residual,
            "residual_verified": residual_verified,
            "final_state": None,
            "ok": False,
        }

        with self._lock:
            if ok and residual_verified:
                receipt["final_state"] = STATE_TERMINATED
                receipt["ok"] = True
                if dry_run:
                    # Zero external side effects: the ledger STATE is left
                    # untouched; the receipt still lands in the local audit
                    # trail as ``teardown_dry_run`` (an audit of a dry run).
                    self._audit("teardown_dry_run", {"receipt": _public_receipt(receipt)},
                                now_ts=now)
                else:
                    self.mark_terminated(receipt=receipt, now_ts=now)
            else:
                detail = {
                    "failed_step": failed_step,
                    "residual_verified": residual_verified,
                    "residual": residual,
                    "reason": reason,
                    "dry_run": dry_run,
                }
                receipt["final_state"] = STATE_TRIPPED
                receipt["ok"] = False
                if dry_run:
                    self._audit("teardown_dry_run_failed",
                                {"receipt": _public_receipt(receipt), **detail},
                                now_ts=now)
                else:
                    # Alarmed: park in ``tripped``. Never silently clean.
                    self.mark_alarmed(detail, now_ts=now)
            self.persist()
        return receipt

    # -- read-only views --------------------------------------------------------------

    def final_totals(self) -> dict:
        with self._lock:
            return {
                "accrued_gpu_usd": self._data["accrued_gpu_usd"],
                "accrued_storage_usd": self._data["accrued_storage_usd"],
                "accrued_egress_usd": self._data["accrued_egress_usd"],
                "total_estimated_usd": self._data["total_estimated_usd"],
                "hard_cap_usd": self._data["hard_cap_usd"],
                "dispatch_breaker_usd": self._data["dispatch_breaker_usd"],
            }

    def snapshot(self) -> dict:
        """Deep-ish read-only copy of the ledger (safe for HTTP responses)."""
        with self._lock:
            return copy.deepcopy(self._data)


def _normalise_hook_result(raw: Any) -> tuple[bool, str, list]:
    """Normalise a hook return value to ``(ok, detail, residual_list)``."""
    if isinstance(raw, dict):
        ok = bool(raw.get("ok"))
        detail = str(raw.get("detail", ""))[:400]
        residual = raw.get("residual")
        if not isinstance(residual, list):
            residual = []
        return ok, detail, [str(item) for item in residual]
    if isinstance(raw, bool):
        return raw, ("hook returned True" if raw else "hook returned False"), []
    return False, f"unexpected hook result type {type(raw).__name__}", []


def _public_receipt(receipt: Mapping[str, Any] | None) -> dict | None:
    """The receipt minus anything that could carry identifiers we must not log."""
    if not receipt:
        return None
    return {
        "schema_version": receipt.get("schema_version"),
        "dry_run": receipt.get("dry_run"),
        "reason": receipt.get("reason"),
        "steps": [
            {"step": s.get("step"), "status": s.get("status"), "detail": s.get("detail")}
            for s in receipt.get("steps", [])
        ],
        "residual_verified": receipt.get("residual_verified"),
        "final_state": receipt.get("final_state"),
        "ok": receipt.get("ok"),
    }


def _empty_receipt(*, node_id: str, dry_run: bool, reason: str | None, now: float,
                   skipped: bool) -> dict:
    step_names = ("drain", "stop_pod", "terminate_pod", "revoke_token", "verify_zero_residual")
    return {
        "schema_version": TEARDOWN_SCHEMA_VERSION,
        "node_id": node_id,
        "dry_run": bool(dry_run),
        "reason": reason,
        "started_at": utc_now_iso(now),
        "finished_at": utc_now_iso(now),
        "steps": [
            {"step": name, "status": "skipped" if skipped else "ok",
             "detail": "already terminated" if skipped else "", "dry_run": dry_run}
            for name in step_names
        ],
        "residual": [],
        "residual_verified": True,
        "final_state": STATE_TERMINATED,
        "ok": True,
    }


# ---------------------------------------------------------------------------
# Health circuit breaker (spec §3.7; seam S9 — single-node case of the RFC
# owner-preemption handoff; @vesper: instant local fallback, zero hung slots)
# ---------------------------------------------------------------------------


class HealthCircuitBreaker:
    """Consecutive-failure circuit breaker for the rented node's health probe.

    * ``failure_threshold`` consecutive probe failures (default 2) open the
      circuit IMMEDIATELY — dispatch decisions then return the local
      fallback (:data:`FALLBACK_ROUTE` = ``local-basalt``) with an explicit
      :data:`SPILLOVER_REASON_UNHEALTHY` reason, so no slot ever hangs
      waiting on a sick pod (spec §3.7).
    * After ``cooldown_sec`` the breaker goes ``half_open`` and allows
      exactly ONE probe request; success closes it, failure re-opens it with
      a fresh cooldown.
    * Clock injectable; every method accepts ``now_ts`` for determinism.
    """

    STATE_CLOSED = "closed"
    STATE_OPEN = "open"
    STATE_HALF_OPEN = "half_open"

    def __init__(self, *, failure_threshold: int = DEFAULT_BREAKER_FAILURE_THRESHOLD,
                 cooldown_sec: float = DEFAULT_BREAKER_COOLDOWN_SEC,
                 clock: Callable[[], float] = time.time,
                 name: str = "rented-basalt") -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if cooldown_sec < 0:
            raise ValueError("cooldown_sec must be >= 0")
        self._lock = threading.RLock()
        self._clock = clock
        self._threshold = int(failure_threshold)
        self._cooldown_sec = float(cooldown_sec)
        self.name = name
        self._state = self.STATE_CLOSED
        self._consecutive_failures = 0
        self._opened_at: float | None = None
        self._probe_in_flight = False
        self._last_failure_detail: str | None = None

    def _now(self, now_ts: float | None) -> float:
        return self._clock() if now_ts is None else float(now_ts)

    # -- probe outcomes ---------------------------------------------------------

    def record_success(self, now_ts: float | None = None) -> None:
        """A healthy probe (or a successful half-open probe) closes the circuit."""
        now = self._now(now_ts)
        with self._lock:
            self._state = self.STATE_CLOSED
            self._consecutive_failures = 0
            self._opened_at = None
            self._probe_in_flight = False
            self._last_failure_detail = None

    def record_failure(self, detail: str | None = None, now_ts: float | None = None) -> None:
        """A failed probe (pod error / disconnect / timeout) counts toward open."""
        now = self._now(now_ts)
        with self._lock:
            self._consecutive_failures += 1
            self._last_failure_detail = detail
            self._probe_in_flight = False
            if self._state == self.STATE_HALF_OPEN or self._consecutive_failures >= self._threshold:
                # Half-open probe failure re-opens; closed reaches threshold.
                self._state = self.STATE_OPEN
                self._opened_at = now

    # -- state ---------------------------------------------------------------------

    def is_open(self, now_ts: float | None = None) -> bool:
        """True when dispatches must NOT go to the rented node right now."""
        return self.effective_state(now_ts) == self.STATE_OPEN

    def effective_state(self, now_ts: float | None = None) -> str:
        """Current state, transitioning ``open -> half_open`` after cooldown."""
        now = self._now(now_ts)
        with self._lock:
            if (
                self._state == self.STATE_OPEN
                and self._opened_at is not None
                and self._cooldown_sec >= 0
                and (now - self._opened_at) >= self._cooldown_sec
            ):
                self._state = self.STATE_HALF_OPEN
                self._probe_in_flight = False
            return self._state

    def allow_request(self, now_ts: float | None = None) -> bool:
        """May a request go to the rented node? Half-open allows ONE probe."""
        state = self.effective_state(now_ts)
        with self._lock:
            if state == self.STATE_CLOSED:
                return True
            if state == self.STATE_HALF_OPEN and not self._probe_in_flight:
                self._probe_in_flight = True
                return True
            return False

    # -- routing decision (instant local fallback; spec §3.1 step 5) ------------------

    def route_decision(self, now_ts: float | None = None) -> dict:
        """``{allowed, route, fallback_route, spillover_reason, state, ...}``.

        When the circuit is not allowing requests the decision ALWAYS carries
        ``fallback_route='local-basalt'`` and an explicit ``spillover_reason``
        so the dispatcher reroutes instantly instead of hanging a slot.
        """
        now = self._now(now_ts)
        state = self.effective_state(now)
        allowed = self.allow_request(now)
        decision = {
            "allowed": allowed,
            "route": "rented-basalt" if allowed else None,
            "fallback_route": FALLBACK_ROUTE if not allowed else None,
            "spillover_reason": SPILLOVER_REASON_UNHEALTHY if not allowed else None,
            "state": self.effective_state(now),
            "consecutive_failures": self._consecutive_failures,
            "last_failure_detail": self._last_failure_detail,
        }
        return decision

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "name": self.name,
                "state": self._state,
                "failure_threshold": self._threshold,
                "cooldown_sec": self._cooldown_sec,
                "consecutive_failures": self._consecutive_failures,
                "opened_at": utc_now_iso(self._opened_at) if self._opened_at is not None else None,
                "probe_in_flight": self._probe_in_flight,
                "last_failure_detail": self._last_failure_detail,
                "fallback_route": FALLBACK_ROUTE,
            }


# ---------------------------------------------------------------------------
# Metadata-only coop telemetry (spec §5.2; seam S4/D7; @vesper L430)
# ---------------------------------------------------------------------------

#: The ONLY fields a telemetry record may carry. Anything else is stripped;
#: forbidden keys (below) reject the record outright.
TELEMETRY_ALLOWED_FIELDS = (
    "timestamp",
    "node_id",
    "task_id",
    "tokens_in",
    "tokens_out",
    "prefix_hit_rate",
    "ttft_ms",
    "tok_per_s",
    "cancel_release_ms",
    "estimated_cost_usd",
    "status",
)

TELEMETRY_NUMERIC_FIELDS = (
    "tokens_in",
    "tokens_out",
    "prefix_hit_rate",
    "ttft_ms",
    "tok_per_s",
    "cancel_release_ms",
    "estimated_cost_usd",
)

TELEMETRY_ID_FIELDS = ("node_id", "task_id", "status")

#: Keys whose presence rejects the record: prompts, responses, repo paths and
#: secrets must NEVER reach ``coop-telemetry.jsonl`` (spec §5.2, @vesper L430,
#: G0-R3 scrubber contract).
TELEMETRY_FORBIDDEN_KEYS = frozenset({
    "prompt", "prompts", "messages", "message", "response", "responses",
    "completion", "completions", "content", "text", "system", "system_prompt",
    "tool_input", "tool_result", "tool_output", "args", "argv", "command",
    "repo", "repo_path", "repository", "cwd", "path", "file_path", "filepath",
    "dir", "directory", "worktree", "log", "logs", "stdout", "stderr",
    "api_key", "apikey", "key", "token", "tokens", "secret", "secrets",
    "password", "passwd", "credential", "credentials", "authorization",
    "auth", "bearer", "cookie", "session", "session_key", "env", "environ",
    "environment", "headers", "private_key", "signature",
})

#: Secret-shaped values (provider keys, JWTs, bearer tokens, opaque base64 blobs)
#: reject the record even inside an allowed field. Fail-closed: a suspect id is
#: dropped, not logged.
TELEMETRY_SECRET_VALUE_RE = re.compile(
    r"(?i)"
    r"(?:\b(?:sk|pk|rk|rpa|ghp|gho|ghu|ghs|ghr|github_pat|xox[baprs]|ya29|AIza|glpat|AKIA)[-_][A-Za-z0-9_\-]{8,}\b"
    r"|\beyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\b"
    r"|bearer\s+[A-Za-z0-9._~+/\-]{16,}=*"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|[A-Za-z0-9+/]{40,}={0,2}"
    r")"
)

_TELEMETRY_ID_MAX_LEN = 96
_TELEMETRY_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:@/\-]{1,96}$")
_TELEMETRY_SAFE_STATUS_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,48}$")

_PATH_VALUE_RE = re.compile(r"(?:^[A-Za-z]:[\\/]|[\\/]{2}[A-Za-z0-9_.\-]|[~/])")


def sanitize_telemetry_record(record: Any, *, now_ts: float | None = None,
                              clock: Callable[[], float] = time.time) -> dict | None:
    """Coerce ``record`` to the allow-listed telemetry shape, or reject it.

    * not a dict -> ``None``
    * any FORBIDDEN key (case/space-insensitive) -> ``None`` (reject)
    * any allowed string value matching the secret pattern (provider keys,
      JWTs, bearer tokens, PEM blocks, opaque base64 blobs), or any id/status
      field exceeding strict length/charset caps or carrying a path/drive
      pattern -> ``None`` (reject)
    * unknown keys are stripped; numeric fields coerce (bad values -> ``None``);
      ``timestamp`` defaults to now (UTC ISO ``Z``).
    """
    if not isinstance(record, Mapping):
        return None
    clean: dict[str, Any] = {}
    for key, value in record.items():
        if not isinstance(key, str):
            return None
        norm = key.strip().lower().replace("-", "_")
        if norm in TELEMETRY_FORBIDDEN_KEYS:
            return None
    for field in TELEMETRY_ALLOWED_FIELDS:
        if field not in record:
            continue
        value = record[field]
        if field in TELEMETRY_NUMERIC_FIELDS:
            if isinstance(value, bool) or value is None:
                clean[field] = None
                continue
            try:
                num = float(value)
            except (TypeError, ValueError):
                clean[field] = None
                continue
            clean[field] = None if not math.isfinite(num) else num
        else:
            if value is None:
                clean[field] = None
                continue
            text = str(value).strip()
            if TELEMETRY_SECRET_VALUE_RE.search(text):
                return None
            if field == "status":
                if text and not _TELEMETRY_SAFE_STATUS_RE.match(text):
                    return None
            elif field in TELEMETRY_ID_FIELDS:
                if _PATH_VALUE_RE.search(text):
                    return None
                if text and (len(text) > _TELEMETRY_ID_MAX_LEN or not _TELEMETRY_SAFE_ID_RE.match(text)):
                    return None
            clean[field] = text
    if "timestamp" not in clean or not clean.get("timestamp"):
        clean["timestamp"] = utc_now_iso(
            float(now_ts) if now_ts is not None else clock()
        )
    return clean


def record_coop_telemetry(record: Any, *, state_dir: Any = None, path: Any = None,
                          now_ts: float | None = None,
                          clock: Callable[[], float] = time.time) -> dict | None:
    """Append one sanitized metadata-only record to ``coop-telemetry.jsonl``.

    Returns the written record dict, or ``None`` when the record was rejected
    (forbidden key / secret-shaped value) — a rejected record is NEVER
    written, and rejection is not an error for the caller's happy path.
    """
    clean = sanitize_telemetry_record(record, now_ts=now_ts, clock=clock)
    if clean is None:
        return None
    clean.setdefault("schema_version", TELEMETRY_SCHEMA_VERSION)
    target = pathlib.Path(path) if path is not None else default_telemetry_path(state_dir)
    line = json.dumps(clean, ensure_ascii=False, sort_keys=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line + "\n")
    return clean


def read_coop_telemetry(*, state_dir: Any = None, path: Any = None,
                        limit: int | None = None) -> list[dict]:
    """Tolerant reader for ``coop-telemetry.jsonl`` (bad lines are skipped)."""
    target = pathlib.Path(path) if path is not None else default_telemetry_path(state_dir)
    if not target.is_file():
        return []
    rows: list[dict] = []
    try:
        with open(target, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    rows.append(parsed)
                    if limit is not None and len(rows) >= limit:
                        break
    except OSError:
        return []
    return rows


# ---------------------------------------------------------------------------
# Process-default circuit breaker (the router/dispatcher process owns the live
# probe history; the status endpoint reports this process's breaker)
# ---------------------------------------------------------------------------

_DEFAULT_BREAKER: HealthCircuitBreaker | None = None
_DEFAULT_BREAKER_LOCK = threading.Lock()


def get_default_breaker() -> HealthCircuitBreaker:
    """The process-global :class:`HealthCircuitBreaker` (created on first use)."""
    global _DEFAULT_BREAKER
    with _DEFAULT_BREAKER_LOCK:
        if _DEFAULT_BREAKER is None:
            _DEFAULT_BREAKER = HealthCircuitBreaker(name="rented-basalt")
        return _DEFAULT_BREAKER


def reset_default_breaker() -> None:
    """Drop the process-global breaker (tests; the next call recreates it)."""
    global _DEFAULT_BREAKER
    with _DEFAULT_BREAKER_LOCK:
        _DEFAULT_BREAKER = None


# ---------------------------------------------------------------------------
# Status snapshot + thin HTTP handler (Monolith Freeze: server.py delegates)
# ---------------------------------------------------------------------------


def build_status_snapshot(*, state_dir: Any = None, ledger_path: Any = None,
                          breaker: HealthCircuitBreaker | None = None,
                          now_ts: float | None = None) -> dict:
    """Read-only snapshot: ledger + watchdog evaluation + breaker + telemetry.

    Constructs a FRESH ledger from disk on every call (the endpoint must
    reflect CLI/other-process writes) and never mutates anything. Raises
    :class:`PilotLedgerError` when the ledger file is corrupt — the HTTP
    handler maps that to a fail-closed 503. ``breaker=None`` reports the
    process-default breaker (:func:`get_default_breaker`).
    """
    now = time.time() if now_ts is None else float(now_ts)
    ledger = PilotBudgetLedger(state_dir=state_dir, ledger_path=ledger_path)
    data = ledger.snapshot()  # reload() inside; raises on corrupt file
    watchdog = ledger.evaluate_watchdog(now_ts=now)
    if breaker is None:
        breaker = get_default_breaker()
    telemetry_path = (
        pathlib.Path(pathlib.Path(ledger_path).parent / TELEMETRY_FILENAME)
        if ledger_path is not None
        else default_telemetry_path(state_dir)
    )
    telemetry_records = len(read_coop_telemetry(path=telemetry_path))
    hard_cap = data["hard_cap_usd"]
    total = data["total_estimated_usd"]
    return {
        "schema_version": STATUS_SCHEMA_VERSION,
        "generated_at": utc_now_iso(now),
        "node_id": data["node_id"],
        "provider": data["provider"],
        "state": data["state"],
        "ledger_path": str(ledger.path),
        "budget": {
            "hard_cap_usd": hard_cap,
            "dispatch_breaker_usd": data["dispatch_breaker_usd"],
            "hourly_rate_usd": data["hourly_rate_usd"],
            "storage_gb_rate": data["storage_gb_rate"],
            "egress_gb_rate": data["egress_gb_rate"],
            "accrued_gpu_usd": data["accrued_gpu_usd"],
            "accrued_storage_usd": data["accrued_storage_usd"],
            "accrued_egress_usd": data["accrued_egress_usd"],
            "total_estimated_usd": total,
            "utilization_pct_of_hard_cap": round(total / hard_cap * 100.0, 4) if hard_cap > 0 else None,
            "rows": len(data["rows"]),
            "audit_events": len(data["audit_events"]),
        },
        "clock": {
            "started_at": data["started_at"],
            "last_active_at": data["last_active_at"],
            "wall_clock_ttl_sec": data["wall_clock_ttl_sec"],
            "idle_kill_sec": data["idle_kill_sec"],
            "wall_clock_elapsed_sec": watchdog.get("wall_clock_elapsed_sec"),
            "idle_elapsed_sec": watchdog.get("idle_elapsed_sec"),
        },
        "watchdog": watchdog,
        "circuit_breaker": breaker.snapshot() if breaker is not None else None,
        "coop_telemetry": {
            "path": str(telemetry_path),
            "records": telemetry_records,
        },
        "secrets_exposed": False,
    }


def handle_get_pilot_status(handler: Any, path: str, parts: list, query: dict,
                            *, srv: Any = None) -> bool:
    """Handle ``GET /api/pilot/rented-5090/status``. ``False`` when no match.

    Read-only contract (wp-1j5.8): returns the ledger + watchdog + breaker
    snapshot; NEVER mutates state, NEVER exposes secrets, and is NOT a
    mutating spend route (no POST/DELETE shape exists here at all).

    Auth: fail-closed — a human session token or an authenticated agent
    Bearer token is required (``handler._require_authenticated_caller``);
    unauthenticated callers get 401. There is deliberately no unauthenticated
    loopback exception on this money-adjacent surface.
    """
    if len(parts) < 2 or parts[0] != "api" or parts[1] != "pilot":
        return False
    if len(parts) == 4 and parts[2] == "rented-5090" and parts[3] == "status":
        pass  # exact route
    else:
        handler._json(404, {"ok": False, "error": f"unknown route: {path}", "code": "not_found"})
        return True
    caller = handler._require_authenticated_caller(drain_body=True)
    if caller is None:
        return True  # 401 already sent by the auth helper
    try:
        snapshot = build_status_snapshot()
    except PilotLedgerError as exc:
        handler._json(503, {"ok": False, "error": str(exc), "code": REASON_LEDGER_UNREADABLE})
        return True
    except Exception as exc:  # never 500 with a stack trace on a read-only route
        handler._json(500, {"ok": False, "error": f"status snapshot failed: {type(exc).__name__}",
                            "code": "status_failed"})
        return True
    payload = {"ok": True, **snapshot}
    payload["caller"] = {"kind": caller.get("kind"), "tier": caller.get("tier")}
    handler._json(200, payload)
    return True


__all__ = [
    "DEFAULT_HARD_CAP_USD",
    "DEFAULT_DISPATCH_BREAKER_USD",
    "DISPATCH_BREAKER_FRACTION",
    "DEFAULT_HOURLY_RATE_USD",
    "DEFAULT_STORAGE_GB_RATE_USD",
    "DEFAULT_EGRESS_GB_RATE_USD",
    "DEFAULT_WALL_CLOCK_TTL_SEC",
    "DEFAULT_IDLE_KILL_SEC",
    "DEFAULT_DRAIN_TIMEOUT_S",
    "DEFAULT_NODE_ID",
    "DEFAULT_PROVIDER",
    "FALLBACK_ROUTE",
    "SPILLOVER_REASON_UNHEALTHY",
    "SPILLOVER_REASON_BUDGET",
    "SPILLOVER_REASON_CAP",
    "STATE_INACTIVE",
    "STATE_ACTIVE",
    "STATE_DRAINING",
    "STATE_TRIPPED",
    "STATE_TERMINATED",
    "VALID_STATES",
    "TELEMETRY_ALLOWED_FIELDS",
    "TELEMETRY_FORBIDDEN_KEYS",
    "PilotLifecycleError",
    "PilotLedgerError",
    "PilotBudgetLedger",
    "HealthCircuitBreaker",
    "MockProviderHook",
    "default_state_dir",
    "default_ledger_path",
    "default_telemetry_path",
    "get_default_breaker",
    "reset_default_breaker",
    "utc_now_iso",
    "sanitize_telemetry_record",
    "record_coop_telemetry",
    "read_coop_telemetry",
    "build_status_snapshot",
    "handle_get_pilot_status",
]