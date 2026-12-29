"""$0 Apple M4 Pro LAN Compute spillover launch helpers (wp-1j5.15).

Single extraction point ``server.py`` delegates to for the M4 LAN spillover
leg of ``/api/runs/launch``::

    local-basalt (RTX 5090, capped) -> lan-m4 (M4 Pro 48 GB, <= 2 slots/node)
        -> helium -> OpenRouter

Design invariants (mirroring ``packages/howl/internal/runner/lan_spillover.go``):

* :func:`count_active_lan_slots` mirrors Go ``CountActiveLANM4Runs``:
  ``status == "running"`` meta records whose ``model`` or ``resolved_model``
  is lan-m4, dead-PID entries skipped, live busy warm workers counted once
  per ``run_id`` (deduped against the meta scan).
* :func:`try_select_lan_spillover` returns a *sanitized* selection dict —
  never raw bearer token values, only the env var name. The adapter's raw
  ``target["bearer_token"]`` is dropped here.
* :func:`build_lan_m4_worker_env` runs strictly *after* ``scrub_pup_env``:
  it re-injects the LAN base URL + bearer into a copy of the already-scrubbed
  env (Go parity: ``ApplyLANM4EnvPostScrub``). The token value exists only in
  the in-memory subprocess env passed to ``Popen`` — never in ``.meta.json``,
  never in the Gate0 settings JSON (``write_isolated_gate0_settings`` persists
  its env map to disk, so it only ever receives ``settings_safe_env``).
* Registry resolution reads ``remote_node_registry`` module attributes at call
  time (``REMOTE_NODES_ENV_VAR`` / ``DEFAULT_REMOTE_NODES_PATH``) so the
  ``tests/_isolation.py`` sandbox redirect applies: hermetic tests never touch
  the live ``~/.wolfepack``, and an absent registry yields a clean
  ``no_enabled_lan_node`` fall-through with zero network calls.

Stdlib + pure wolfeden helpers only (``providers``, ``basalt_slots``,
``remote_node_registry``); never imports ``server``.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
from typing import Any, Mapping

import basalt_slots as _bs
import providers as _providers
import remote_basalt_adapter as _rba
import remote_node_registry as _rnr

__all__ = [
    "LAN_M4_MODEL_ALIAS",
    "LAN_M4_RESOLVED_MODEL",
    "LAN_TOKEN_FALLBACK",
    "LAN_ACTIVE_TOTAL_KEY",
    "LAN_POOL_MODEL_ALIAS",
    "parse_compute_model_selector",
    "is_lan_compute_model",
    "is_compute_model_selector",
    "local_primary_model",
    "count_active_lan_slots",
    "try_select_lan_spillover",
    "resolve_direct_lan_launch",
    "build_lan_m4_worker_env",
    "build_lan_spillover_seed_meta",
]

#: Explicit ``--model`` alias for the $0 M4 Pro LAN node (Go: ``LANM4ModelAlias``).
#: Deprecated wp-pi2.2 compat alias — it still resolves, preferring ``m4-pro-48g``.
LAN_M4_MODEL_ALIAS = "lan-m4"
#: Node-agnostic pool alias (Go: ``LANPoolAlias``).
LAN_POOL_MODEL_ALIAS = "lan"
#: Normalized model route recorded in run meta (Go: ``LANM4DefaultResolvedModel``).
LAN_M4_RESOLVED_MODEL = "lan-m4/qwen4-35b-a3b"
#: Local placeholder bearer when no token env var is set (never a real secret).
LAN_TOKEN_FALLBACK = "lan-m4-local"
#: Aggregate key for the all-nodes total in ``count_active_lan_slots`` output.
LAN_ACTIVE_TOTAL_KEY = "__total__"

#: wp-pi2.2 grammar re-export (single source of truth lives in ``providers``).
parse_compute_model_selector = _providers.parse_compute_model_selector
is_lan_compute_model = _providers.is_lan_compute_model
is_compute_model_selector = _providers.is_compute_model_selector
local_primary_model = _providers.local_primary_model

_META_SUFFIX = ".meta.json"
_META_STATUS_RUNNING = "running"
#: Env keys re-injected post-scrub (Go parity: ``ApplyLANM4EnvPostScrub``).
_POST_SCRUB_REPLACE_KEYS = frozenset({
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
})
#: Bearer-token env var names must be plain UPPER_SNAKE identifiers.
_LAN_TOKEN_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


def _iter_warm_workers(warm_workers: Any) -> list[Any]:
    """Snapshot workers from a pool object (``._workers`` mapping) or an iterable."""
    if warm_workers is None:
        return []
    inner = getattr(warm_workers, "_workers", None)
    if isinstance(inner, Mapping):
        try:
            return list(inner.values())
        except Exception:  # noqa: BLE001 - telemetry must never break a launch
            return []
    if isinstance(warm_workers, Mapping):
        try:
            return list(warm_workers.values())
        except Exception:
            return []
    try:
        return list(warm_workers)
    except Exception:
        return []


def count_active_lan_slots(runs_dir: Any = None, warm_workers: Any = None) -> dict[str, int]:
    """Count live active lan-m4 Pups per ``node_id`` plus ``"__total__"``.

    Sources, deduped by ``run_id`` (warm workers first, their in-memory state
    is fresher than disk):

    (a) live, busy warm workers whose ``model`` is lan-m4, attributed by their
        ``lan_node_id``;
    (b) ``runs_dir/*.meta.json`` records with ``status == "running"`` whose
        ``model`` or ``resolved_model`` is lan-m4, attributed by their
        ``lan_node_id``, skipping entries whose recorded ``pid`` is set
        (> 0) and no longer alive (stale after a server restart).
    """
    counts: dict[str, int] = {LAN_ACTIVE_TOTAL_KEY: 0}
    seen_run_ids: set[str] = set()

    def _bump(node_id: Any) -> None:
        nid = str(node_id or "").strip().lower()
        if nid:
            counts[nid] = counts.get(nid, 0) + 1
        counts[LAN_ACTIVE_TOTAL_KEY] = counts.get(LAN_ACTIVE_TOTAL_KEY, 0) + 1

    for worker in _iter_warm_workers(warm_workers):
        try:
            if not worker.is_alive() or not getattr(worker, "busy", False):
                continue
            if not _providers.is_lan_m4_model(str(getattr(worker, "model", "") or "")):
                continue
            run_id = str(getattr(worker, "run_id", "") or "")
            if run_id:
                if run_id in seen_run_ids:
                    continue
                seen_run_ids.add(run_id)
            _bump(getattr(worker, "lan_node_id", "") or "")
        except Exception:  # noqa: BLE001 - a broken worker attr must not break counting
            continue

    root = pathlib.Path(runs_dir) if runs_dir else None
    if root is not None:
        try:
            meta_paths = sorted(root.glob("*%s" % _META_SUFFIX))
        except OSError:
            meta_paths = []
        for path in meta_paths:
            run_id = path.name[: -len(_META_SUFFIX)]
            if not run_id or run_id in seen_run_ids:
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeDecodeError):
                continue
            if not isinstance(raw, Mapping):
                continue
            if str(raw.get("status") or "") != _META_STATUS_RUNNING:
                continue
            if not (
                _providers.is_lan_m4_model(str(raw.get("model") or ""))
                or _providers.is_lan_m4_model(str(raw.get("resolved_model") or ""))
            ):
                continue
            pid = raw.get("pid")
            if (
                isinstance(pid, int)
                and not isinstance(pid, bool)
                and pid > 0
                and not _bs.is_pid_alive(pid)
            ):
                continue
            seen_run_ids.add(run_id)
            _bump(raw.get("lan_node_id") or "")
    return counts


def _resolve_models_fn(probe_fn: Any = None, models_fn: Any = None) -> Any:
    """wp-pi2.2: model discovery rides with the production health probe.

    An explicitly injected ``models_fn`` always wins. Otherwise discovery is
    enabled only when ``probe_fn`` is ``None`` (the production prober): hermetic
    tests inject probe stubs, so they never make a real ``/v1/models`` network
    call and keep resolving to the configured/legacy model.
    """
    if models_fn is not None:
        return models_fn
    return None if probe_fn is not None else _rba.discover_lan_node_models


def _resolved_model_route(route: str, served: Any, legacy_default: str = "") -> str:
    """Build the meta ``resolved_model`` route string (wp-pi2.2).

    ``<route>/<served>`` when a model is known (explicit ``<model>``, the
    node's configured ``model_id``, or ``/v1/models`` discovery), else the
    ``lan-m4`` compat default or a clean ``<route>/default``.
    """
    served = str(served or "").strip()
    if served:
        return "%s/%s" % (str(route or "").strip() or LAN_POOL_MODEL_ALIAS, served)
    return str(legacy_default or "").strip() or "%s/default" % (str(route or "").strip() or LAN_POOL_MODEL_ALIAS)


def _resolve_registry_path(registry_path: Any = None) -> str:
    """Resolve the remote-nodes registry the way ``remote_node_registry`` does.

    Explicit arg > ``WOLFEPACK_REMOTE_NODES_PATH`` env > module default, read
    from the ``remote_node_registry`` module attributes at call time so the
    test-isolation sandbox redirect applies (hermetic tests never touch the
    live ``~/.wolfepack``).
    """
    if registry_path is not None and str(registry_path).strip():
        return str(registry_path).strip()
    env_path = str(os.environ.get(_rnr.REMOTE_NODES_ENV_VAR, "") or "").strip()
    if env_path:
        return env_path
    return str(_rnr.DEFAULT_REMOTE_NODES_PATH)


def try_select_lan_spillover(
    *,
    runs_dir: Any = None,
    warm_workers: Any = None,
    role: str = "",
    label: str = "",
    priority: str = "",
    workload_class: str = "",
    registry_path: Any = None,
    probe_fn: Any = None,
    environ: Mapping[str, str] | None = None,
    require_health_probe: bool = True,
    models_fn: Any = None,
) -> dict[str, Any]:
    """Try to route a slot-denied Pup onto a $0 LAN compute node.

    Returns a SANITIZED dict — never raw bearer token values, only:
    ``selected``, ``node_id``, ``label``, ``base_url``, ``model``,
    ``served_model``, ``resolved_model``, ``auth_token_env``, ``max_slots``,
    ``active_slots``, ``reason``, ``detail``, ``fallback``. Selection failures
    (blocked workload, no node, slots full, circuit open, unreachable) are
    returned as ``selected: False`` with the adapter's reason and ``"helium"``
    fallback — the caller keeps its existing spill chain untouched.

    wp-pi2.2: the pool is ordered least-loaded ``(priority, active/max,
    active, node_id)`` and per-node ``max_slots`` is honoured (clamped 1..16,
    no hard ``<= 2`` cap). ``models_fn`` follows :func:`_resolve_models_fn`.
    """
    active = count_active_lan_slots(runs_dir, warm_workers=warm_workers)
    try:
        res = _providers.resolve_lan_compute_spillover(
            role=role,
            label=label,
            priority=priority,
            workload_class=workload_class,
            active_lan_slots=active,
            registry_path=_resolve_registry_path(registry_path),
            probe_fn=probe_fn,
            environ=environ,
            require_health_probe=require_health_probe,
            models_fn=_resolve_models_fn(probe_fn, models_fn),
        )
    except Exception as exc:  # noqa: BLE001 - a spillover failure must never break a launch
        return {
            "selected": False,
            "node_id": "",
            "label": "",
            "base_url": "",
            "model": LAN_M4_MODEL_ALIAS,
            "served_model": None,
            "resolved_model": LAN_M4_RESOLVED_MODEL,
            "auth_token_env": None,
            "max_slots": 0,
            "active_slots": 0,
            "reason": "lan_spillover_error",
            "detail": str(exc)[:200],
            "fallback": "helium",
        }
    target = res.get("target") if isinstance(res.get("target"), Mapping) else {}
    node_id = str(target.get("node_id") or "")
    served = str(target.get("served_model") or "").strip()
    return {
        "selected": bool(res.get("selected")),
        "node_id": node_id,
        "label": str(target.get("label") or ""),
        "base_url": str(target.get("base_url") or ""),
        "model": LAN_M4_MODEL_ALIAS,
        "served_model": served or None,
        "resolved_model": _resolved_model_route(LAN_M4_MODEL_ALIAS, served, LAN_M4_RESOLVED_MODEL),
        # Env var NAME only; the adapter's raw bearer_token is dropped here.
        "auth_token_env": target.get("auth_token_env") or None,
        "max_slots": int(target.get("max_slots") or 0),
        "active_slots": int(active.get(node_id, 0) or 0) if node_id else 0,
        "reason": str(res.get("reason") or ""),
        "detail": str(res.get("detail") or ""),
        "fallback": res.get("fallback") or None,
    }


def resolve_direct_lan_launch(
    model: Any,
    *,
    runs_dir: Any = None,
    warm_workers: Any = None,
    role: str = "",
    label: str = "",
    priority: str = "",
    workload_class: str = "",
    registry_path: Any = None,
    probe_fn: Any = None,
    environ: Mapping[str, str] | None = None,
    models_fn: Any = None,
    require_health_probe: bool = True,
) -> dict[str, Any]:
    """Resolve a node-agnostic compute selector for ``/api/runs/launch`` (wp-pi2.2).

    ``model`` is one of ``lan`` / ``lan-pool`` / ``node:<node_id>`` /
    ``node:<node_id>/<model>`` / ``lan-m4`` / ``lan-m4/<model>`` /
    ``local`` / ``local-primary`` (see
    :func:`providers.parse_compute_model_selector`).

    Returns a dict with ``kind``, ``selector``, ``selected``, ``target``
    (sanitized — never a raw bearer token), ``eff_model``, ``resolved_model``,
    ``local_model``, ``active_slots`` and, on refusal, ``error`` /
    ``error_code`` / ``status``:

    * ``local`` → ``local_model`` names the highest-priority local engine; the
      caller keeps its normal local route (whose own local→lan spillover still
      applies when caps bind). Nothing is refused here.
    * ``lan`` / ``node:`` / ``lan-m4`` → a $0 ``lan_compute`` node is selected
      with EVERY spillover guard intact (workload block, SSRF, ``RENTED_GPU_
      SPEND_LOCKED``, per-node slots clamped 1..16, health probe, circuit
      breaker). A strict ``node:<id>`` pin refuses cleanly (409) when the node
      is unknown, disabled, spend-locked or rented — it never silently spills.
    """
    raw = str(model or "")
    sel = _providers.parse_compute_model_selector(raw)
    kind = str(sel.get("kind") or "")
    base: dict[str, Any] = {
        "kind": kind,
        "selector": sel,
        "selected": False,
        "target": None,
        "eff_model": "",
        "resolved_model": "",
        "local_model": "",
        "active_slots": 0,
        "error": "",
        "error_code": "",
        "status": 0,
    }
    if kind == _providers.SELECTOR_KIND_INVALID:
        base.update({
            "error": str(sel.get("error") or "invalid compute selector"),
            "error_code": "compute_selector_invalid",
            "status": 400,
        })
        return base
    if kind == _providers.SELECTOR_KIND_LOCAL:
        local_model = _providers.local_primary_model()
        base.update({
            "eff_model": local_model,
            "resolved_model": local_model,
            "local_model": local_model,
        })
        return base

    is_compat = kind == _providers.SELECTOR_KIND_LAN_M4
    route = LAN_M4_MODEL_ALIAS if is_compat else ""  # pins/pools resolve after selection
    pin = str(sel.get("node_id") or "") if kind == _providers.SELECTOR_KIND_NODE else ""
    prefer = str(sel.get("node_id") or "") if is_compat else ""
    active = count_active_lan_slots(runs_dir, warm_workers=warm_workers)
    try:
        res = _providers.resolve_lan_compute_spillover(
            role=role,
            label=label,
            priority=priority,
            workload_class=workload_class,
            active_lan_slots=active,
            registry_path=_resolve_registry_path(registry_path),
            probe_fn=probe_fn,
            environ=environ,
            require_health_probe=require_health_probe,
            pin_node_id=pin,
            prefer_node_id=prefer,
            explicit_model=str(sel.get("model") or ""),
            models_fn=_resolve_models_fn(probe_fn, models_fn),
        )
    except Exception as exc:  # noqa: BLE001 - a selection failure must never 500 a launch
        base.update({
            "error": "lan compute selection failed: %s" % str(exc)[:160],
            "error_code": "lan_selection_error",
            "status": 409,
        })
        return base
    if not res.get("selected"):
        reason = str(res.get("reason") or "lan_unavailable")
        detail = str(res.get("detail") or "")
        base.update({
            "error": detail or reason,
            "error_code": reason,
            "status": 409,
            "reason": reason,
            "detail": detail,
        })
        return base

    target_raw = res.get("target") if isinstance(res.get("target"), Mapping) else {}
    node_id = str(target_raw.get("node_id") or "").strip().lower()
    # wp-pi2.2: the meta route is the SELECTOR's own route (Go parity:
    # ``ComputeSelectorRoute``), not the node it happened to land on. A pool
    # "lan" launch stays "lan" and the node it reached is recorded in
    # ``lan_node_id``; a pin records "node:<id>".
    if is_compat:
        route = LAN_M4_MODEL_ALIAS
    elif kind == _providers.SELECTOR_KIND_NODE and node_id:
        route = "%s%s" % (_providers.NODE_SELECTOR_PREFIX, node_id)
    else:
        route = LAN_POOL_MODEL_ALIAS
    served = str(target_raw.get("served_model") or "").strip()
    eff_model = route
    resolved_model = _resolved_model_route(
        route, served, LAN_M4_RESOLVED_MODEL if is_compat else ""
    )
    base.update({
        "selected": True,
        "eff_model": eff_model,
        "resolved_model": resolved_model,
        "active_slots": int(active.get(node_id, 0) or 0) if node_id else 0,
        # SANITIZED target: env var NAME only — the adapter's raw bearer_token is
        # dropped here and re-read post-scrub by build_lan_m4_worker_env.
        "target": {
            "selected": True,
            "node_id": node_id,
            "label": str(target_raw.get("label") or ""),
            "base_url": str(target_raw.get("base_url") or ""),
            "engine": str(target_raw.get("engine") or ""),
            "model": served or LAN_M4_MODEL_ALIAS,
            "served_model": served or None,
            "resolved_model": resolved_model,
            "auth_token_env": target_raw.get("auth_token_env") or None,
            "max_slots": int(target_raw.get("max_slots") or 0),
            "context_ceiling": int(target_raw.get("context_ceiling") or 0),
            "active_slots": int(active.get(node_id, 0) or 0) if node_id else 0,
            "reason": str(res.get("reason") or ""),
            "detail": str(res.get("detail") or ""),
            "fallback": None,
            "selector_kind": kind,
        },
    })
    return base


def build_lan_m4_worker_env(
    env: Mapping[str, str],
    lan_target: Any,
    *,
    host_environ: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build the post-scrub subprocess env + disk-safe Gate0 env for an M4 Pup.

    Must be called *after* ``scrub_pup_env`` has stripped host credentials.
    Returns ``(worker_env, settings_safe_env)``:

    * ``worker_env`` — a copy of *env* with stale ``ANTHROPIC_BASE_URL`` /
      ``ANTHROPIC_AUTH_TOKEN`` / ``ANTHROPIC_API_KEY`` (any casing) removed,
      then the LAN endpoint + bearer re-injected (Go parity:
      ``ApplyLANM4EnvPostScrub``), plus the ``ANTHROPIC_MODEL`` / default-model
      pins and the CCR model overrides popped. The bearer is read ONLY from
      ``host_environ`` (default ``os.environ``) by env var NAME; it lives only
      in this in-memory dict handed to ``Popen``.
    * ``settings_safe_env`` — exactly ``{"ANTHROPIC_MODEL", "ANTHROPIC_BASE_URL"}``;
      safe to persist via ``write_isolated_gate0_settings`` (which writes the
      env map to a temp JSON on disk). Strictly zero secrets.

    Raises ``remote_node_registry.RemoteNodeUrlError`` (a ``ValueError``) when
    the target URL fails the LAN SSRF guard — fail-closed: the caller must not
    spawn with an unvalidated URL.
    """
    target = lan_target if isinstance(lan_target, Mapping) else {}
    base_url = _rnr.validate_remote_node_url(
        str(target.get("base_url") or "").strip(),
        node_class="lan_compute",
    )
    # wp-pi2.2: the served model (explicit ``<model>``, the node's configured
    # ``model_id``, or ``/v1/models`` discovery) wins; the legacy ``lan-m4``
    # alias stays the fallback so existing callers see zero change.
    target_model = (
        str(target.get("served_model") or "").strip()
        or str(target.get("model") or "").strip()
        or LAN_M4_MODEL_ALIAS
    )

    env_name = str(target.get("auth_token_env") or "").strip()
    token = ""
    if env_name and _LAN_TOKEN_ENV_RE.match(env_name):
        token = str(
            (host_environ if host_environ is not None else os.environ).get(env_name) or ""
        ).strip()
    if not token:
        token = LAN_TOKEN_FALLBACK

    worker_env = dict(env) if isinstance(env, Mapping) else {}
    for key in list(worker_env):
        if str(key).upper() in _POST_SCRUB_REPLACE_KEYS:
            worker_env.pop(key, None)
    worker_env["ANTHROPIC_BASE_URL"] = base_url
    worker_env["ANTHROPIC_AUTH_TOKEN"] = token
    worker_env["ANTHROPIC_API_KEY"] = token
    worker_env["ANTHROPIC_MODEL"] = target_model
    worker_env["ANTHROPIC_DEFAULT_SONNET_MODEL"] = target_model
    worker_env["ANTHROPIC_DEFAULT_OPUS_MODEL"] = target_model
    worker_env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = target_model
    worker_env.pop("CCR_CLAUDE_CODE_MODEL", None)
    worker_env.pop("CODEXL_CLAUDE_CODE_MODEL", None)

    settings_safe_env = {
        "ANTHROPIC_MODEL": target_model,
        "ANTHROPIC_BASE_URL": base_url,
    }
    return worker_env, settings_safe_env


def build_lan_spillover_seed_meta(
    *,
    lan_target: Any,
    spillover_from: str = "",
    active_at_launch: int = 0,
    cap: int = 0,
    reason: str = "",
    chain_attempted: Any = None,
    model: str = "",
) -> dict[str, Any]:
    """Non-secret ``meta.json`` fields for a Pup routed onto $0 LAN compute.

    Never contains a token value: only the node id / label / base URL, the
    hardware-neutral ``LAN Compute (<label>)`` billing label (wp-pi2.2; was
    ``M4 LAN (<label>)``), ``fallback_level: 1``, the ``[lan-compute]`` /
    ``[lan-m4-spillover]`` notice and the standard ``spillover_*`` telemetry
    block from :func:`basalt_slots.spillover_meta_fields` (``chain_attempted``
    defaults to the lan leg itself).

    wp-pi2.2: ``model`` overrides the meta model route (a direct selector
    launch passes its ``eff_model``); ``resolved_model`` is taken from the
    target when an explicit/configured/discovered model is known, else the
    ``lan-m4`` compat default. An empty ``spillover_from`` marks a DIRECT
    selector launch (its notice differs from the slot-cap spill notice).
    """
    target = lan_target if isinstance(lan_target, Mapping) else {}
    node_id = str(target.get("node_id") or "").strip()
    node_label = str(target.get("label") or node_id or "LAN node").strip()
    model = (
        str(model or "").strip()
        or str(target.get("model") or "").strip()
        or LAN_M4_MODEL_ALIAS
    )
    active_at_launch = int(active_at_launch or 0)
    cap = int(cap or 0)
    spillover_from = str(spillover_from or "").strip()
    resolved_model = str(target.get("resolved_model") or "").strip() or LAN_M4_RESOLVED_MODEL
    if spillover_from:
        notice = "[lan-m4-spillover] %d/%d local slots in use; spilled over %s -> %s (%s)." % (
            active_at_launch,
            cap,
            spillover_from,
            model,
            node_label,
        )
    else:
        notice = "[lan-compute] Direct $0 route to %s (%s)." % (model, node_label)
    fields: dict[str, Any] = {
        "model": model,
        "resolved_model": resolved_model,
        "transport": "lan_http",
        "billing_source": "local",
        "billing_label": "LAN Compute (%s)" % node_label,
        "fallback_level": 1,
        "lan_node_id": node_id,
        "lan_node_label": node_label,
        "lan_node_base_url": str(target.get("base_url") or "").strip(),
        "fallback_notice": notice,
    }
    fields.update(_bs.spillover_meta_fields(
        spillover_from=spillover_from,
        spillover_to=model,
        active_at_launch=active_at_launch,
        cap=cap,
        reason=str(reason or "").strip() or _bs.SPILLOVER_REASON_CAP_REACHED,
        chain_attempted=chain_attempted,
    ))
    return fields