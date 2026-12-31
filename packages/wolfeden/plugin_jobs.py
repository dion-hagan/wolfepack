"""Plugin async job discovery + Core job-runner bridge (Bead wp-3qi.18, ``jobs.async@1.0.0``).

Stdlib only. Discovery reads ``plugins/*/plugin.json`` manifests that declare
``contributes.jobs`` from two roots and serves the frozen
``wolfeden-plugin-jobs.v1`` JSON contract:

1. the bundled repo ``plugins/`` directory (source ``"bundled"``);
2. the user plugins directory ``~/.wolfepack/plugins/`` (source ``"user"``,
   overridable via ``WOLFEPACK_USER_PLUGINS_DIR`` or ``WOLFEPACK_HOME/plugins``,
   mirroring :mod:`plugin_schedules`).

Only manifests that pass :func:`plugin_contracts.validate_manifest` and
:func:`plugin_contracts.preflight_plugin` with verdict ``READY`` *and* declare
``contributes.jobs`` are exposed. Every job gets a globally unique,
deterministic kind ``plugin:<plugin_id>:<job_id>`` — the exact ``kind`` string
:mod:`job_runner` dispatches through its ``plugin:`` prefix handler.

**Core owns execution, plugins only execute one scoped RPC call.** The queue,
lane concurrency, retries with exponential backoff, crash recovery,
cancellation, timeouts and SSE progress all stay in :mod:`job_runner`.
:class:`PluginJobBridge` connects the discovered catalog to a runner:

* :meth:`PluginJobBridge.attach` registers the bridge as the runner's
  ``plugin:`` prefix handler via ``register_prefix_handler``;
* :meth:`PluginJobBridge.enqueue_plugin_job` validates the (plugin, job) pair
  against the catalog, refuses degraded/quarantined plugins cleanly, and
  enqueues ``plugin:<pid>:<jid>`` with the job's declared ``lane``,
  ``maxRetries`` and ``timeoutSec`` (``owner_kind="plugin"``);
* dispatch forwards ``rpc:<method>`` through an **injectable**
  ``rpc_invoker(plugin_id, method, payload, *, timeout_s, cancel_check)`` —
  the default is subprocess-RPC host dispatch
  (:func:`default_rpc_invoker` through :func:`default_plugin_host`);
* **quarantine isolation** (mirroring :mod:`plugin_schedules`): a plugin
  marked ``standby_degraded`` or ``quarantined`` (via the injected
  ``health_fn`` or :meth:`PluginJobBridge.set_plugin_health`) fails any
  dispatched job fast and clean with :class:`job_runner.PermanentJobError` —
  no retry, no circuit-breaker trip, no subprocess spawn;
* per-job ``concurrency`` caps are honoured in-process: an over-cap dispatch
  raises :class:`PluginJobBusyError`, which Core retries with backoff until a
  slot frees.

The endpoint is pure, already-validated JSON, served with
``Cache-Control: no-store`` like ``/api/plugins/schedules``.

server.py keeps only the thin delegation (Monolith Freeze, section 22)::

    import plugin_jobs as _plugin_jobs
    if _plugin_jobs.handle_get_plugin_jobs(self, path):
        return

Execution wiring (server startup, also a thin delegation)::

    _plugin_jobs.default_bridge().attach(_job_runner.get_default_job_runner())
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path
from typing import Any, Callable

import job_runner
import plugin_contracts as pc

__all__ = [
    "JOBS_SCHEMA",
    "JOBS_ROUTE_PATH",
    "JOB_KEY_PREFIX",
    "HEALTH_OK",
    "HEALTH_STANDBY_DEGRADED",
    "HEALTH_QUARANTINED",
    "BLOCKED_HEALTH_STATES",
    "DEFAULT_LANE",
    "DEFAULT_TIMEOUT_SEC",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_CONCURRENCY",
    "PluginJobBusyError",
    "PluginJobBridge",
    "default_bundled_plugins_dir",
    "default_user_plugins_dir",
    "default_bridge",
    "default_plugin_host",
    "set_default_plugin_host",
    "default_health_fn",
    "default_rpc_invoker",
    "wire_default_plugin_jobs",
    "make_job_key",
    "discover_plugin_jobs",
    "handle_get_plugin_jobs",
]

JOBS_SCHEMA = "wolfeden-plugin-jobs.v1"
JOBS_ROUTE_PATH = "/api/plugins/jobs"

#: Every plugin-contributed async job kind starts with this prefix, which is
#: also the :mod:`job_runner` prefix-handler hook and the schedule key prefix,
#: so plugin work can never collide with core ``kind`` registrations.
JOB_KEY_PREFIX = "plugin:"

# Plugin health states the bridge isolates on (mirrors plugin_host constants;
# a degraded plugin is an expected offline condition, a quarantined one a
# host-enforced ban — both fail dispatched jobs fast, never retry, never spawn).
HEALTH_OK = "ok"
HEALTH_STANDBY_DEGRADED = "standby_degraded"
HEALTH_QUARANTINED = "quarantined"
BLOCKED_HEALTH_STATES: frozenset[str] = frozenset({
    HEALTH_STANDBY_DEGRADED,
    HEALTH_QUARANTINED,
})

# Manifest defaults applied when a job entry omits an optional field. These
# mirror the bounds validated by plugin_contracts._validate_jobs.
DEFAULT_LANE = "default"
DEFAULT_TIMEOUT_SEC = 120
DEFAULT_MAX_RETRIES = 2
DEFAULT_CONCURRENCY = 1

#: Hard cap on a single plugin.json read during discovery (defence in depth).
_MAX_MANIFEST_BYTES = 1_000_000

#: Hard cap on error entries returned in discovery payloads.
_MAX_ERRORS = 100

#: Cap on stored/served free-text reasons coming from plugin input.
_MAX_REASON_LEN = 300

#: :mod:`job_runner` caps a job ``kind`` at 96 characters; the bridge refuses
#: to build a kind that cannot be enqueued.
_MAX_JOB_KIND_LEN = 96

#: Best-effort redaction for host filesystem paths in error messages.
_HOST_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\][^\s'\")]+|/(?:Users|home|root|tmp|var|private|opt)/[^\s'\")]+)"
)

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

#: ``rpc_invoker(plugin_id, method, payload, *, timeout_s, cancel_check)``.
RpcInvoker = Callable[..., Any]
#: ``health_fn(plugin_id) -> state string``.
HealthFn = Callable[[str], Any]


# ---------------------------------------------------------------------------
# Errors & small helpers
# ---------------------------------------------------------------------------


class PluginJobBusyError(RuntimeError):
    """Raised when a dispatch hits the job's in-process ``concurrency`` cap.

    Deliberately *transient*: :mod:`job_runner` retries it with backoff until a
    slot frees, so sustained contention dead-letters per the job's declared
    ``maxRetries`` budget instead of silently exceeding the cap.
    """


def _repo_root() -> Path:
    """Repo root (``packages/wolfeden/../..``) for bundled-plugin discovery."""
    return Path(__file__).resolve().parents[2]


def default_bundled_plugins_dir() -> Path:
    """Bundled ``plugins/`` directory shipped with the repo."""
    return _repo_root() / "plugins"


def default_user_plugins_dir() -> Path:
    """Zone B user plugins root (mirrors :mod:`plugin_schedules`).

    Resolution order: explicit ``WOLFEPACK_USER_PLUGINS_DIR`` env, then
    ``WOLFEPACK_HOME/plugins``, then ``~/.wolfepack/plugins``.
    """
    env_override = str(os.environ.get("WOLFEPACK_USER_PLUGINS_DIR") or "").strip()
    if env_override:
        return Path(env_override).expanduser()
    wolf_home = str(os.environ.get("WOLFEPACK_HOME") or "").strip()
    if wolf_home:
        return Path(wolf_home).expanduser() / "plugins"
    return Path.home() / ".wolfepack" / "plugins"


def make_job_key(plugin_id: str, job_id: str) -> str:
    """Build the deterministic, collision-proof ``plugin:<pid>:<jid>`` kind.

    Both components are regex-validated by the manifest contract (plugin ids
    and async job ids cannot contain ``:``), so the kind is unambiguous and
    reversible. This is exactly the ``kind`` string :mod:`job_runner` stores
    and dispatches through its ``plugin:`` prefix handler.
    """
    pid = str(plugin_id)
    jid = str(job_id)
    if ":" in pid or ":" in jid or not pid or not jid:
        raise ValueError("plugin id and job id must be non-empty and colon-free")
    return f"{JOB_KEY_PREFIX}{pid}:{jid}"


def _int_field(value: Any, default: int) -> int:
    """``value`` when it is a real int (``bool`` is not one here), else ``default``.

    Catalog records normally come from validated manifests; a raw or hand-built
    record may still carry ``None``/``True`` for a numeric field, which must
    fall back to the default rather than raise mid-enqueue.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _is_under(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _redact_paths(message: str) -> str:
    """Scrub raw host filesystem paths from error messages."""
    return _HOST_PATH_RE.sub("<path>", message)


def _sanitize_text(value: Any, max_len: int = _MAX_REASON_LEN) -> str:
    """Normalize plugin-supplied free text: strip control chars, redact paths, clip."""
    text = value if isinstance(value, str) else str(value)
    text = _CONTROL_RE.sub(" ", text)
    text = _redact_paths(text)
    if len(text) > max_len:
        text = text[:max_len]
    return text.strip()


def _error_entry(plugin_id: str, source: str, code: str, message: str) -> dict[str, str]:
    return {
        "pluginId": plugin_id,
        "source": source,
        "code": code,
        "message": _redact_paths(message),
    }


def _record_error(
    errors: list[dict[str, str]],
    plugin_id: str,
    source: str,
    code: str,
    message: str,
) -> None:
    """Append a sanitized error entry unless the response error cap is reached."""
    if len(errors) >= _MAX_ERRORS:
        return
    errors.append(_error_entry(plugin_id, source, code, message))


def _read_manifest_json(manifest_path: Path) -> Any:
    """Read plugin.json bytes; reject BOMs and non-object roots (house style)."""
    raw = manifest_path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("plugin.json must be UTF-8 without BOM")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("plugin.json root must be a JSON object")
    return data


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _normalize_plugin_jobs(manifest: dict[str, Any], source: str) -> list[dict[str, Any]]:
    """Normalize a READY job manifest into frozen-contract records.

    Runs *after* :func:`plugin_contracts.validate_manifest`, so ids, lanes and
    ``rpc:`` actions are already contract-validated; the type checks below are
    defence in depth only. Out-of-range numerics fall back to the manifest
    defaults rather than dropping the whole job.
    """
    plugin_id = str(manifest.get("id", ""))
    plugin_name = str(manifest.get("name", ""))
    plugin_version = str(manifest.get("version", ""))
    records: list[dict[str, Any]] = []
    for job in manifest.get("contributes", {}).get("jobs", []):
        if not isinstance(job, dict):
            continue
        jid = job.get("id")
        action = job.get("action")
        if not isinstance(jid, str) or not isinstance(action, str):
            continue
        if not action.startswith("rpc:"):
            continue  # validate_manifest already rejected non-rpc actions.
        method = action[len("rpc:"):]

        lane = job.get("lane")
        if not isinstance(lane, str) or lane not in pc.JOB_LANES:
            lane = DEFAULT_LANE
        timeout_sec = job.get("timeoutSec")
        if isinstance(timeout_sec, bool) or not isinstance(timeout_sec, int) or not 1 <= timeout_sec <= 3600:
            timeout_sec = DEFAULT_TIMEOUT_SEC
        max_retries = job.get("maxRetries")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or not 0 <= max_retries <= 10:
            max_retries = DEFAULT_MAX_RETRIES
        concurrency = job.get("concurrency")
        if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not 1 <= concurrency <= 4:
            concurrency = DEFAULT_CONCURRENCY

        record: dict[str, Any] = {
            "id": jid,
            "key": make_job_key(plugin_id, jid),
            "pluginId": plugin_id,
            "pluginName": plugin_name,
            "pluginVersion": plugin_version,
            "source": source,
            "action": action,
            "rpcMethod": method,
            "lane": lane,
            "timeoutSec": timeout_sec,
            "maxRetries": max_retries,
            "concurrency": concurrency,
        }
        description = job.get("description")
        if isinstance(description, str) and description.strip():
            record["description"] = description
        records.append(record)
    return records


def _scan_root(
    root: Path,
    source: str,
    errors: list[dict[str, str]],
) -> list[tuple[str, list[dict[str, Any]]]]:
    """Collect ``(plugin_id, records)`` batches from ``<root>/*/plugin.json``.

    One batch per contributing plugin directory, so the caller can merge by
    manifest id and detect two directories claiming one id. Never raises: a
    missing/unreadable root yields nothing, and each bad plugin is isolated
    into *errors* so good plugins still load.
    """
    batches: list[tuple[str, list[dict[str, Any]]]] = []
    try:
        root_resolved = root.resolve(strict=False)
        entries = sorted(root.iterdir())
    except OSError:
        return batches  # Root absent or unreadable: nothing contributed from here.

    for entry in entries:
        pid = entry.name
        stage = "read"
        try:
            # Defence in depth: reject symlinks before calling is_dir()/is_file()
            # so external targets are never followed or statted.
            if entry.is_symlink():
                _record_error(
                    errors, pid, source, "PLUGIN_SYMLINK_SKIPPED",
                    "plugin directories that are symlinks are not loaded",
                )
                continue
            if not entry.is_dir():
                continue
            manifest_path = entry / "plugin.json"
            if manifest_path.is_symlink():
                _record_error(
                    errors, pid, source, "PLUGIN_SYMLINK_SKIPPED",
                    "plugin.json manifests that are symlinks are not loaded",
                )
                continue
            if not manifest_path.is_file():
                continue
            resolved_dir = entry.resolve(strict=False)
            if not _is_under(resolved_dir, root_resolved):
                _record_error(
                    errors, pid, source, "PLUGIN_DIR_ESCAPES_ROOT",
                    "resolved plugin directory escapes the plugins root; refusing",
                )
                continue
            resolved_manifest = manifest_path.resolve(strict=False)
            if not _is_under(resolved_manifest, resolved_dir):
                _record_error(
                    errors, pid, source, "MANIFEST_SYMLINK_ESCAPE",
                    "plugin.json resolves outside its plugin directory; refusing",
                )
                continue
            if manifest_path.stat().st_size > _MAX_MANIFEST_BYTES:
                _record_error(
                    errors, pid, source, "MANIFEST_TOO_LARGE",
                    f"plugin.json exceeds {_MAX_MANIFEST_BYTES} bytes",
                )
                continue
            data = _read_manifest_json(manifest_path)

            stage = "validate"
            contributes = data.get("contributes") if isinstance(data.get("contributes"), dict) else {}
            if "jobs" not in contributes:
                continue  # Not a jobs plugin: nothing to expose, not an error.

            validation = pc.validate_manifest(data)
            if not validation["ok"]:
                first = validation["errors"][0]
                _record_error(
                    errors, pid, source, str(first["code"]),
                    f"{first['field']}: {first['message']} "
                    f"({len(validation['errors'])} error(s))",
                )
                continue
            preflight = pc.preflight_plugin(data)
            if preflight.get("verdict") != "READY":
                _record_error(
                    errors, pid, source, "PREFLIGHT_NOT_READY",
                    f"preflight verdict {preflight.get('verdict')!r}",
                )
                continue
            normalized = _normalize_plugin_jobs(data, source)
            if normalized:
                batches.append((str(data.get("id", "")), normalized))
        except OSError as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_READ_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: unable to read plugin manifest ({type(exc).__name__})",
            )
        except RecursionError:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_PARSE_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: manifest exceeds maximum nesting depth",
            )
        except ValueError as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_PARSE_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: invalid plugin.json ({type(exc).__name__})"
                if stage == "read"
                else f"{pid}: plugin validation failed ({type(exc).__name__})",
            )
        except Exception as exc:
            _record_error(
                errors,
                pid,
                source,
                "MANIFEST_READ_ERROR" if stage == "read" else "PLUGIN_VALIDATION_ERROR",
                f"{pid}: unable to read plugin manifest ({type(exc).__name__})"
                if stage == "read"
                else f"{pid}: plugin validation failed ({type(exc).__name__})",
            )
    return batches


def discover_plugin_jobs(
    *,
    bundled_dir: Path | str | None = None,
    user_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Build the frozen ``wolfeden-plugin-jobs.v1`` payload.

    Bundled jobs are listed first; a user plugin with the same manifest
    id overrides its bundled counterpart (first-seen position is kept). Two
    directories in the *same* root declaring one manifest id report a
    ``PLUGIN_ID_DUPLICATE`` error and the first is kept. Explicit
    ``bundled_dir``/``user_dir`` arguments exist for hermetic tests.
    """
    errors: list[dict[str, str]] = []
    bundled_root = Path(bundled_dir) if bundled_dir is not None else default_bundled_plugins_dir()
    user_root = Path(user_dir) if user_dir is not None else default_user_plugins_dir()

    merged: dict[str, dict[str, Any]] = {}
    for root, source in ((bundled_root, "bundled"), (user_root, "user")):
        for plugin_id, records in _scan_root(root, source, errors):
            slot = merged.get(plugin_id)
            if slot is None:
                merged[plugin_id] = {"source": source, "records": records}
            elif slot["source"] == source:
                _record_error(
                    errors, plugin_id, source, "PLUGIN_ID_DUPLICATE",
                    "two plugin directories declare the same manifest id; keeping the first",
                )
            else:
                # User root overrides the bundled plugin with the same id.
                slot["source"] = source
                slot["records"] = records

    jobs = [rec for slot in merged.values() for rec in slot["records"]]
    return {
        "ok": True,
        "schema": JOBS_SCHEMA,
        "jobs": jobs,
        "errors": errors,
    }


def _records_from_discovery(discovery: Any) -> list[dict[str, Any]]:
    """Job records from a :func:`discover_plugin_jobs` payload or a bare list."""
    records = discovery.get("jobs") if isinstance(discovery, dict) else discovery
    if not isinstance(records, list):
        return []
    return [rec for rec in records if isinstance(rec, dict) and str(rec.get("key") or "")]


# ---------------------------------------------------------------------------
# Default subprocess-RPC host dispatch
# ---------------------------------------------------------------------------

_default_host: Any | None = None
_default_host_lock = threading.Lock()


def default_plugin_host() -> Any:
    """Process-wide subprocess-RPC host used by :func:`default_rpc_invoker`.

    Created lazily on first use so importing this module never pulls in
    :mod:`plugin_host`; production wiring points it at the server's own host
    via :func:`set_default_plugin_host`.
    """
    global _default_host
    if _default_host is None:
        with _default_host_lock:
            if _default_host is None:
                import plugin_host  # Lazy: keeps this module's import graph light.

                _default_host = plugin_host.PluginHost()
    return _default_host


def set_default_plugin_host(host: Any) -> None:
    """Point :func:`default_rpc_invoker` at *host* (``None`` resets to lazy)."""
    global _default_host
    with _default_host_lock:
        _default_host = host


def default_health_fn(plugin_id: str) -> str:
    """Query :func:`default_plugin_host` for *plugin_id*'s health state.

    Matches :meth:`plugin_host.PluginHost.health` (returns a ``PluginHealth``
    with ``.state``). Fails open to :data:`HEALTH_OK` when the host or plugin
    lookup is unavailable, mirroring :meth:`PluginJobBridge.plugin_health`.
    """
    try:
        health = default_plugin_host().health(plugin_id)
    except Exception:  # noqa: BLE001 - fail open when host/plugin lookup is unavailable
        return HEALTH_OK
    state = getattr(health, "state", None)
    if state is None and isinstance(health, dict):
        state = health.get("state")
    text = str(state or "").strip()
    return text or HEALTH_OK


def default_rpc_invoker(
    plugin_id: str,
    method: str,
    payload: dict[str, Any],
    *,
    timeout_s: float,
    cancel_check: Any = None,
) -> Any:
    """Subprocess-RPC host dispatch: forward one scoped plugin job call.

    Cancellation is checked before dispatch (the runner re-checks after the
    handler returns). A plugin that is not registered with the host, or whose
    worker refuses the call, raises — a transient error Core retries per the
    job's declared budget.
    """
    if callable(cancel_check) and cancel_check():
        raise job_runner.JobCancelledError(
            "job cancelled before plugin RPC dispatch for %r" % plugin_id
        )
    host = default_plugin_host()
    timeout_ms = max(1, int(float(timeout_s) * 1000))
    return host.call(plugin_id, method, payload, timeout_ms=timeout_ms)


# ---------------------------------------------------------------------------
# The bridge
# ---------------------------------------------------------------------------


class PluginJobBridge:
    """Connects discovered plugin jobs to a Core :class:`job_runner.JobRunner`.

    **Core owns everything about execution**: the SQLite WAL queue, lane
    concurrency, retries with exponential backoff, crash recovery,
    cancellation, timeouts and SSE progress stay in :mod:`job_runner`. A
    plugin only ever executes its own scoped ``rpc:<method>`` call through the
    (injectable) RPC invoker — this module never spawns or imports plugin code
    beyond the default host dispatch.

    Thread-safe (``RLock``): catalog reads, health overrides and the
    per-job concurrency counters are guarded; the RPC call itself runs
    *outside* the lock so a slow plugin never blocks ``snapshot()`` or a
    sibling job.
    """

    def __init__(
        self,
        *,
        discovery: Any = None,
        rpc_invoker: RpcInvoker | None = None,
        health_fn: HealthFn | None = None,
        runner: Any = None,
    ) -> None:
        if rpc_invoker is not None and not callable(rpc_invoker):
            raise ValueError("rpc_invoker must be callable")
        if health_fn is not None and not callable(health_fn):
            raise ValueError("health_fn must be callable")
        self._lock = threading.RLock()
        self._jobs: dict[str, dict[str, Any]] = {}
        self._health: dict[str, str] = {}
        self._in_flight: dict[str, int] = {}
        self._last_errors: list[dict[str, str]] = []
        self._rpc_invoker = rpc_invoker
        self._health_fn = health_fn
        if discovery is not None:
            self.load(discovery)
        if runner is not None:
            self.attach(runner)

    # -- definition loading ---------------------------------------------------

    def load(self, discovery: Any) -> int:
        """(Re)load job definitions from a discovery payload or bare record list.

        Records are keyed by their ``plugin:<pid>:<jid>`` kind, so a reload
        replaces the whole catalog atomically. In-flight counters survive a
        reload: they are keyed by kind and release themselves when the running
        invocation finishes. Returns the number of loaded jobs.
        """
        records = _records_from_discovery(discovery)
        with self._lock:
            new_jobs: dict[str, dict[str, Any]] = {}
            for record in records:
                key = str(record.get("key") or "")
                if not key:
                    continue
                new_jobs[key] = record
            self._jobs = new_jobs
            return len(new_jobs)

    def refresh(
        self,
        *,
        bundled_dir: Path | str | None = None,
        user_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        """Re-run discovery from disk and reload the catalog."""
        payload = discover_plugin_jobs(bundled_dir=bundled_dir, user_dir=user_dir)
        count = self.load(payload)
        with self._lock:
            self._last_errors = [dict(e) for e in (payload.get("errors") or []) if isinstance(e, dict)]
        return {"ok": True, "count": count, "errors": payload.get("errors", [])}

    # -- read accessors ---------------------------------------------------------

    def keys(self) -> list[str]:
        with self._lock:
            return sorted(self._jobs)

    def get_record(self, key: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._jobs.get(str(key))
            return dict(record) if record is not None else None

    def catalog(self) -> list[dict[str, Any]]:
        """Every discovered job record, in discovery order (bundled first)."""
        with self._lock:
            return [dict(record) for record in self._jobs.values()]

    def snapshot(self) -> dict[str, Any]:
        """Full ``wolfeden-plugin-jobs.v1``-shaped view (catalog + last errors)."""
        with self._lock:
            jobs = [dict(record) for record in self._jobs.values()]
            errors = [dict(entry) for entry in self._last_errors]
        return {"ok": True, "schema": JOBS_SCHEMA, "jobs": jobs, "errors": errors}

    # -- health --------------------------------------------------------------------

    def set_plugin_health(self, plugin_id: str, state: str) -> str:
        """Mark *plugin_id* with a health *state* (e.g. ``standby_degraded``).

        The override wins over the injected ``health_fn`` until replaced. An
        empty/whitespace state resets the plugin to ``ok``.
        """
        pid = str(plugin_id or "")
        normalized = str(state or "").strip() or HEALTH_OK
        with self._lock:
            self._health[pid] = normalized
        return normalized

    def plugin_health(self, plugin_id: str) -> str:
        """Resolved health state: override first, then ``health_fn``, else ``ok``.

        A raising ``health_fn`` fails open (``ok``): the host's own quarantine
        guard still refuses calls from a genuinely bad plugin, and a broken
        probe must not block every job of a healthy one.
        """
        pid = str(plugin_id or "")
        with self._lock:
            override = self._health.get(pid)
            fn = self._health_fn
        if override is not None:
            return override
        if callable(fn):
            try:
                reported = fn(pid)
            except Exception:  # noqa: BLE001 - fail open, the host guard catches bad plugins
                return HEALTH_OK
            text = str(reported or "").strip()
            if text:
                return text
        return HEALTH_OK

    # -- runner wiring ---------------------------------------------------------------

    def attach(self, runner: Any, *, overwrite: bool = False) -> None:
        """Register this bridge as the runner's ``plugin:`` prefix handler.

        Every ``plugin:<pid>:<jid>`` kind then routes to :meth:`_handle_job`
        without the runner knowing anything about plugins. Exact handler
        registrations always win over the prefix hook (Core guarantee).
        """
        if runner is None:
            raise job_runner.JobBadRequest("runner_required", "a JobRunner is required to attach the bridge")
        register = getattr(runner, "register_prefix_handler", None)
        if not callable(register):
            raise job_runner.JobBadRequest("runner_required", "runner has no register_prefix_handler")
        register(JOB_KEY_PREFIX, self._handle_job, overwrite=overwrite)

    # -- enqueue ------------------------------------------------------------------------

    def enqueue_plugin_job(
        self,
        runner: Any,
        plugin_id: str,
        job_id: str,
        payload: dict[str, Any] | None = None,
        *,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Validate and enqueue one catalogued plugin job on *runner*.

        Refuses cleanly (never enqueues) when:

        * the plugin contributes no async jobs at all — ``plugin_not_found``;
        * the plugin exists but not this job — ``plugin_job_not_found``;
        * the plugin is ``standby_degraded`` / ``quarantined`` —
          ``plugin_standby_degraded`` / ``plugin_quarantined`` (409);
        * the ids are colon-bearing/empty, or the composed kind exceeds the
          runner's 96-character kind limit.

        On success the job is enqueued with the catalogued ``lane``,
        ``maxRetries`` and ``timeoutSec``, ``owner_kind="plugin"`` and the
        plugin id, and the runner's job record is returned. Requires
        :meth:`attach` to have run first (the runner only accepts kinds it can
        dispatch).
        """
        pid = str(plugin_id or "")
        jid = str(job_id or "")
        if not pid or not jid or ":" in pid or ":" in jid:
            raise job_runner.JobBadRequest(
                "invalid_plugin_job_ids",
                "plugin_id and job_id must be non-empty and colon-free",
            )
        key = make_job_key(pid, jid)
        if len(key) > _MAX_JOB_KIND_LEN:
            raise job_runner.JobBadRequest(
                "job_kind_too_long",
                "job kind %r exceeds the %d-character limit" % (key, _MAX_JOB_KIND_LEN),
            )

        with self._lock:
            record = self._jobs.get(key)
            plugin_present = any(str(r.get("pluginId")) == pid for r in self._jobs.values())
        if record is None:
            if not plugin_present:
                raise job_runner.JobNotFound(
                    "plugin_not_found",
                    "plugin %r contributes no async jobs (or is not installed)" % pid,
                )
            raise job_runner.JobNotFound(
                "plugin_job_not_found",
                "plugin %r contributes no async job %r" % (pid, jid),
            )

        state = self.plugin_health(pid)
        if state in BLOCKED_HEALTH_STATES:
            raise job_runner.JobConflict(
                "plugin_" + state,
                "plugin %r is %s; enqueueing its async jobs is refused" % (pid, state),
            )

        return runner.enqueue(
            key,
            payload,
            lane=str(record.get("lane") or DEFAULT_LANE),
            max_retries=_int_field(record.get("maxRetries"), DEFAULT_MAX_RETRIES),
            timeout_s=float(_int_field(record.get("timeoutSec"), DEFAULT_TIMEOUT_SEC)),
            owner_kind="plugin",
            plugin_id=pid,
            idempotency_key=idempotency_key,
        )

    # -- dispatch -------------------------------------------------------------------------

    def _handle_job(self, ctx: "job_runner.JobContext") -> Any:
        """The runner's ``plugin:`` prefix hook for one ``plugin:<pid>:<jid>`` job."""
        key = str(ctx.kind)
        remainder = key[len(JOB_KEY_PREFIX):]
        plugin_id, sep, job_id = remainder.partition(":")
        if not sep or not plugin_id or not job_id:
            raise job_runner.PermanentJobError(
                "malformed plugin job kind %r" % key,
                code="plugin_job_malformed",
            )

        with self._lock:
            record = self._jobs.get(key)
        if record is None:
            # The catalog moved (plugin removed/reloaded) between enqueue and
            # dispatch: retrying cannot resurrect it.
            raise job_runner.PermanentJobError(
                "plugin %r no longer contributes async job %r" % (plugin_id, job_id),
                code="plugin_job_unknown",
            )

        state = self.plugin_health(plugin_id)
        if state in BLOCKED_HEALTH_STATES:
            # Quarantine isolation (mirrors plugin_schedules): fail fast and
            # clean — no retry, no circuit-breaker trip, no subprocess spawn.
            raise job_runner.PermanentJobError(
                "plugin %r is %s; async job %r was not executed" % (plugin_id, state, job_id),
                code="plugin_" + state,
            )

        ctx.check_cancelled()

        cap = max(1, _int_field(record.get("concurrency"), DEFAULT_CONCURRENCY))
        with self._lock:
            active = int(self._in_flight.get(key, 0))
            if active >= cap:
                busy = True
            else:
                self._in_flight[key] = active + 1
                busy = False
        if busy:
            # Transient by design: Core's backoff re-dispatches when a slot frees.
            raise PluginJobBusyError(
                "plugin job %r is at its concurrency cap (%d); retry scheduled" % (key, cap)
            )

        invoker = self._rpc_invoker if self._rpc_invoker is not None else default_rpc_invoker
        try:
            return invoker(
                plugin_id,
                str(record.get("rpcMethod") or ""),
                dict(ctx.payload or {}),
                timeout_s=float(_int_field(record.get("timeoutSec"), DEFAULT_TIMEOUT_SEC)),
                cancel_check=ctx.is_cancelled,
            )
        finally:
            with self._lock:
                held = int(self._in_flight.get(key, 0)) - 1
                if held > 0:
                    self._in_flight[key] = held
                else:
                    self._in_flight.pop(key, None)


# ---------------------------------------------------------------------------
# Module-level default bridge + HTTP endpoint
# ---------------------------------------------------------------------------

_default_bridge: PluginJobBridge | None = None
_default_bridge_lock = threading.Lock()


def default_bridge() -> PluginJobBridge:
    """Lazily built process-wide bridge used by the HTTP endpoint."""
    global _default_bridge
    if _default_bridge is None:
        with _default_bridge_lock:
            if _default_bridge is None:
                _default_bridge = PluginJobBridge(
                    discovery=discover_plugin_jobs(),
                    health_fn=default_health_fn,
                )
    return _default_bridge


def wire_default_plugin_jobs(runner: Any = None) -> PluginJobBridge:
    """Idempotently attach :func:`default_bridge` to *runner* (or default runner)."""
    bridge = default_bridge()
    target = runner if runner is not None else job_runner.get_default_job_runner()
    try:
        bridge.attach(target, overwrite=False)
    except job_runner.JobConflict:
        pass
    return bridge


def handle_get_plugin_jobs(
    handler: Any,
    path: str,
    *,
    bridge: PluginJobBridge | None = None,
) -> bool:
    """Serve ``GET /api/plugins/jobs``; return True when *path* was handled.

    Mirrors :func:`plugin_schedules.handle_get_plugin_schedules`: exact-match
    path, 200 with ``Cache-Control: no-store`` (job availability changes as
    plugins are installed/removed), thin ``handler._json`` delegation so
    server.py stays a thin dispatcher (Monolith Freeze). The default bridge
    re-scans disk per request; an injected *bridge* is served as-is for
    hermetic tests.
    """
    if path != JOBS_ROUTE_PATH:
        return False
    if bridge is None:
        bridge = default_bridge()
        bridge.refresh()
    handler._json(200, bridge.snapshot(), extra_headers={"Cache-Control": "no-store"})
    return True