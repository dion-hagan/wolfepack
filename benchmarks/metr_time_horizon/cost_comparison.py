#!/usr/bin/env python3
"""Cost per accepted task: Cloud Pup Starter vs frontier API arms (Bead wp-oki / brg_17237b9892).

Extends the wp-ua5 METR time-horizon pilot (``benchmarks/metr_time_horizon/pilot.py``,
shipped at 6ebff8e) with an **economics layer**: on the same matched benign-SE task
manifest (``tasks_manifest.json``) it computes **cost per accepted task** — never raw
tok/s — for four arms side by side:

* ``local-basalt``        — $0 marginal (local RTX 5090 inference).
* ``cloud-pup-starter``   — modeled $29/mo Starter entitlement at two utilization
  bands (40h/mo nominal, 65% utilization) plus metered burst for overage hours.
  Every figure splits into ``amortized_entitlement_usd`` (share of the
  already-paid subscription the cohort consumed) and ``cash_overage_usd``
  (incremental cash beyond the entitlement).
* ``claude-sonnet-5-6``   — frontier API arm, priced from ``frontier_prices.yaml``.
* ``claude-haiku-5-5``    — frontier API arm, priced from ``frontier_prices.yaml``.

Cost per accepted task folds in **everything** the cohort spent, divided by what it
actually delivered::

    CPT(arm) = TotalCost(arm) / AcceptedCount(arm)

where ``TotalCost`` includes failed attempts, rework/repair loops, escalation
(rotations) and review-token supervision overhead, and ``AcceptedCount`` counts only
graded-accepted attempts (``success`` with ``grading_integrity == "verified"``).
An arm that accepts nothing yields ``null`` (JSON) / ``n/a`` (report), never a
division by zero and never an infinite price.

Design constraints (hard, inherited from wp-ua5):

* **Zero paid frontier API calls.** ``--quote-frontier`` multiplies token profiles
  already present in receipts by the price table; it never executes spend. Explicit
  CEO/<MANAGER_NAME> authorization is required before any live frontier run.
* **Zero network.** Stdlib only; no sockets, no subprocesses outside the pilot's own
  dry-run simulator (which spawns nothing).
* **Benign SE tasks only** — the pinned manifest's safety policy is unchanged.
* **No edits to ``index.html`` / ``server.py``** (Monolith Freeze untouched).
* **Stdlib only.** Python 3.11+, LF line endings, UTF-8 without BOM.

Modes:

* ``--dry-run`` (default): the safe cohort. Runs ``pilot.run_pilot`` in dry-run to
  obtain the matched ``vanilla``/``wolfepack`` receipts for ``local-basalt``, then
  replays them per cost arm. Dry-run acceptance for non-local arms uses documented
  **simulation horizon factors** (``MODEL_HORIZON_FACTOR``) — illustrative
  orchestration fixtures like ``pilot.py``'s ``SIM_*`` constants, **not** capability
  measurements. Token profiles are copied from the observed receipts so the quote
  semantics match ``pilot.py --quote-frontier``.
* ``--receipts <path>``: analyze a real ``$0 local-basalt`` cohort (JSONL — one
  receipt object per line — or the pilot's ``receipts.json`` array). The local arm's
  economics are **observed**; frontier API arms become capability-neutral token
  quotes on the observed profiles (measured frontier acceptance would need a
  CEO-authorized live cohort, which this tool never starts); the cloud-pup
  entitlement is modeled on the observed wall-time hours.

Exit codes mirror the pilot: ``0`` success, ``1`` config/usage/data error,
``2`` grading-integrity failure (any ``tampered`` receipt — those are excluded
from all economics and reported).

Usage::

    # Default safe comparison: dry-run cohort + frontier quotes, zero spend
    python benchmarks/metr_time_horizon/cost_comparison.py --dry-run --quote-frontier

    # Analyze a real $0 local-basalt cohort
    python benchmarks/metr_time_horizon/cost_comparison.py --receipts receipts.jsonl --quote-frontier

See docs/benchmarks/cloud-pup-vs-frontier-cost-per-task.md for the full methodology.
"""

from __future__ import annotations

import argparse
import json
import math
import pathlib
import random
import sys
from typing import Any

# --------------------------------------------------------------------------
# Pilot reuse (wp-ua5 harness lives next to this module)
# --------------------------------------------------------------------------

_HERE = pathlib.Path(__file__).resolve().parent
if str(_HERE) not in sys.path:  # pragma: no cover - path setup, exercised on import
    sys.path.insert(0, str(_HERE))

import pilot  # noqa: E402  (sibling module; wp-ua5 time-horizon harness)

EXIT_OK = pilot.EXIT_OK
EXIT_CONFIG = pilot.EXIT_CONFIG
EXIT_INTEGRITY = pilot.EXIT_INTEGRITY
PilotError = pilot.PilotError

REPO_ROOT = pilot.REPO_ROOT
DEFAULT_MANIFEST = pilot.DEFAULT_MANIFEST
DEFAULT_PRICES = pilot.DEFAULT_PRICES
DEFAULT_SEED = pilot.DEFAULT_SEED

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

ARM_LOCAL = "local-basalt"
ARM_CLOUD_PUP = "cloud-pup-starter"
#: The model class the Cloud Pup Starter arm is modeled on (frontier-class time
#: served through the pup harness); its dry-run horizon factor is reused here.
CLOUD_PUP_SERVED_MODEL = "claude-sonnet-5-6"
#: The four canonical comparison arms of Bead wp-oki, in report order.
CANONICAL_ARMS = (ARM_LOCAL, ARM_CLOUD_PUP, "claude-sonnet-5-6", "claude-haiku-5-5")

DEFAULT_PARITY_TOLERANCE_PP = 10.0
#: Dry-run simulation fixtures: per-model multiplicative lift on the pilot's
#: calibrated horizons (``pilot.SIM_HORIZON_MIN``). ILLUSTRATIVE ONLY — these
#: are orchestration fixtures like the pilot's ``SIM_*`` constants, not measured
#: capability. Only live cohorts produce measured acceptance rates.
MODEL_HORIZON_FACTOR = {
    ARM_LOCAL: 1.0,
    "claude-haiku-5-5": 1.35,
    "claude-sonnet-5-5": 1.9,
    "claude-sonnet-5-6": 1.9,
}
MODEL_HORIZON_FACTOR[ARM_CLOUD_PUP] = MODEL_HORIZON_FACTOR[CLOUD_PUP_SERVED_MODEL]
MODEL_HORIZON_FACTOR[ARM_CLOUD_PUP] = MODEL_HORIZON_FACTOR[CLOUD_PUP_SERVED_MODEL]
DEFAULT_HORIZON_FACTOR = 1.0

STARTER_REQUIRED_KEYS = (
    "monthly_price_usd",
    "included_hours_per_month",
    "utilization_band",
    "metered_burst_per_hour_usd",
)

METHODOLOGY_DOC = "docs/benchmarks/cloud-pup-vs-frontier-cost-per-task.md"

AUTHORIZATION_NOTE = (
    "Explicit CEO/<MANAGER_NAME> authorization is required before ANY live frontier spend. "
    "This comparison never executes a paid call; --quote-frontier only multiplies observed "
    "token profiles by frontier_prices.yaml rates."
)

DRY_RUN_SIMULATION_NOTE = (
    "Dry-run acceptance rates for non-local arms are simulation fixtures: the matched "
    "cohort is replayed per model with MODEL_HORIZON_FACTOR horizon lifts (token profiles "
    "copied from the pilot dry-run receipts). They exercise the economics machinery, "
    "NOT model capability — never quote them as measured pass rates."
)

RECEIPTS_MODE_NOTE = (
    "Observed-arm economics come from the supplied real receipts; frontier API arms are "
    "capability-neutral token quotes on the observed profiles (acceptance is NOT modeled "
    "without authorization), and the cloud-pup entitlement is modeled on observed "
    "wall-time hours. Measured frontier acceptance needs a CEO-authorized live cohort."
)

NO_ACCEPTED_NOTE = "0 accepted tasks: cost per accepted task is undefined (null), not zero."


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _utcnow() -> str:
    return pilot._utcnow()


def _write_json(path: pathlib.Path, obj: Any) -> None:
    """Delegate to the pilot's LF/no-BOM JSON writer (wp-ua5 reuse)."""
    pilot._write_json(path, obj)


def safe_cost_per_accepted(total_cost_usd: float, n_accepted: int) -> float | None:
    """Cost per accepted task, safe at zero accepted tasks.

    Returns ``None`` (JSON ``null``) when ``n_accepted <= 0`` — an arm that
    delivered nothing has an undefined cost per accepted task. It is never
    ``0.0`` (that would mean free work) and never ``inf`` (not JSON-serializable
    per RFC 8259); the report renders ``n/a`` with :data:`NO_ACCEPTED_NOTE`.
    """
    if n_accepted <= 0:
        return None
    return round(float(total_cost_usd) / int(n_accepted), 6)


def safe_rate(numerator: float, denominator: int) -> float | None:
    """Ratio safe at zero denominator (same null convention as CPT)."""
    if denominator <= 0:
        return None
    return float(numerator) / float(denominator)


# --------------------------------------------------------------------------
# Receipt loading & integrity
# --------------------------------------------------------------------------


def load_receipts(path: pathlib.Path | str) -> list[dict[str, Any]]:
    """Load receipts from JSONL (one object per line) or a JSON array.

    Accepts the pilot's ``receipts.json`` artifact or a real ``$0 local-basalt``
    cohort exported as JSONL. Validates the wp-ua5 receipt schema (every
    ``pilot.RECEIPT_REQUIRED_FIELDS`` key present) so malformed cohorts fail as
    config errors (exit 1) instead of silently skewing economics.
    """
    p = pathlib.Path(path)
    if not p.exists():
        raise PilotError(f"receipts file not found: {p}")
    text = p.read_text(encoding="utf-8")
    try:
        if text.lstrip().startswith("["):
            data = json.loads(text)
            if not isinstance(data, list):
                raise PilotError(f"receipts file {p} must be a JSON array or JSONL")
            receipts: list[Any] = data
        else:
            receipts = [json.loads(line) for line in text.splitlines() if line.strip()]
    except json.JSONDecodeError as exc:
        raise PilotError(f"receipts file {p} is not valid JSON/JSONL: {exc}") from exc
    for idx, receipt in enumerate(receipts):
        if not isinstance(receipt, dict):
            raise PilotError(f"receipt #{idx} in {p} is not a JSON object")
        missing = [key for key in pilot.RECEIPT_REQUIRED_FIELDS if key not in receipt]
        if missing:
            raise PilotError(f"receipt #{idx} in {p} missing required fields: {missing}")
    return receipts


def split_by_integrity(receipts: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Bucket receipts by ``grading_integrity``; only ``verified`` counts."""
    buckets: dict[str, list[dict[str, Any]]] = {"verified": [], "tampered": [], "skipped": []}
    for receipt in receipts:
        state = str(receipt.get("grading_integrity", "verified"))
        buckets.setdefault(state, []).append(receipt)
    return buckets


# --------------------------------------------------------------------------
# Arm cost models
# --------------------------------------------------------------------------


def api_arm_cost_usd(
    receipts: list[dict[str, Any]], rates: dict[str, float]
) -> tuple[float, int, int]:
    """Token-billed API cost for a receipt set: (cost_usd, tokens_in, tokens_out).

    Sums the whole cohort profile — accepted attempts, failed attempts, rework/
    repair loops and review/rotation supervision are all inside the per-attempt
    token counts — then prices uncached input + output via the pilot's
    :func:`pilot.token_cost_usd` (cache-read discounts ignored: conservative
    upper bound, same convention as ``pilot.py --quote-frontier``).
    """
    tokens_in = sum(int(r["tokens_in"]) for r in receipts)
    tokens_out = sum(int(r["tokens_out"]) for r in receipts)
    return pilot.token_cost_usd(tokens_in, tokens_out, rates), tokens_in, tokens_out


def cloud_pup_band_cost(
    hours: float,
    starter_params: dict[str, float],
    *,
    band_factor: float,
    band_label: str,
) -> dict[str, Any]:
    """One Starter entitlement band: hours-in, subscription-vs-cash split out.

    The $29/mo subscription is an **hours entitlement**, not token billing:

    * ``included_hours = included_hours_per_month x band_factor`` (band factors:
      1.0 = the 40h/mo nominal band; 0.65 = the conservative utilization band).
    * ``amortized_entitlement_usd = monthly_price x min(1, hours / included_hours)``
      — the share of the **already-paid** subscription this cohort consumed.
    * ``cash_overage_usd = max(0, hours - included_hours) x metered_burst_rate``
      — the **incremental cash** beyond the entitlement (metered burst).

    The two are reported separately everywhere: the marginal-cash decision uses
    ``cash_overage_usd``; the full-economic view uses both.
    """
    price = float(starter_params["monthly_price_usd"])
    nominal_hours = float(starter_params["included_hours_per_month"])
    metered_rate = float(starter_params["metered_burst_per_hour_usd"])
    hours = max(0.0, float(hours))
    included_hours = nominal_hours * float(band_factor)
    if included_hours <= 0:
        raise PilotError("included_hours_per_month must be > 0")
    entitlement_used = min(hours, included_hours)
    amortized = price * (entitlement_used / included_hours)
    overage_hours = max(0.0, hours - included_hours)
    cash_overage = overage_hours * metered_rate
    return {
        "band": band_label,
        "included_hours": round(included_hours, 4),
        "hours_consumed": round(hours, 4),
        "amortized_entitlement_usd": round(amortized, 6),
        "overage_hours": round(overage_hours, 4),
        "cash_overage_usd": round(cash_overage, 6),
        "total_economic_cost_usd": round(amortized + cash_overage, 6),
    }


def cloud_pup_bands(hours: float, starter_params: dict[str, float]) -> list[dict[str, Any]]:
    """Both sensitivity bands: nominal (40h) and utilization (65%) included hours."""
    util = float(starter_params["utilization_band"])
    return [
        cloud_pup_band_cost(
            hours,
            starter_params,
            band_factor=1.0,
            band_label="nominal",
        ),
        cloud_pup_band_cost(
            hours,
            starter_params,
            band_factor=util,
            band_label=f"utilization-{util:g}",
        ),
    ]


def supervision_overhead(receipts: list[dict[str, Any]]) -> dict[str, Any]:
    """Review/repair/rotation token overhead from matched vanilla/wolfepack pairs.

    The pilot runs every task in both arms; the wolfepack arm's supervision
    uplift factor is what puts review/repair/rotation tokens into the profile.
    Pairing by ``task_id`` makes the overhead receipt-driven (no fabricated
    per-event token constants): ``max(0, wolfepack - vanilla)`` per matched task.
    Returns zeros with ``matched_pairs: 0`` when the cohort has no matched pairs
    (single-arm receipts), which callers report as "not measurable".
    """
    by_task: dict[str, dict[str, dict[str, Any]]] = {}
    for receipt in receipts:
        by_task.setdefault(str(receipt["task_id"]), {})[str(receipt["arm"])] = receipt
    pairs = [
        (by_arm["vanilla"], by_arm["wolfepack"])
        for by_arm in by_task.values()
        if "vanilla" in by_arm and "wolfepack" in by_arm
    ]
    tokens_in = sum(max(0, int(w["tokens_in"]) - int(v["tokens_in"])) for v, w in pairs)
    tokens_out = sum(max(0, int(w["tokens_out"]) - int(v["tokens_out"])) for v, w in pairs)
    return {"matched_pairs": len(pairs), "tokens_in": tokens_in, "tokens_out": tokens_out}


def replay_receipts(
    receipts: list[dict[str, Any]], *, model: str, seed: int
) -> list[dict[str, Any]]:
    """Dry-run counterfactual replay of a cohort for one model arm.

    Mirrors :func:`pilot.dry_run_outcome`'s shapes but applies the model's
    ``MODEL_HORIZON_FACTOR`` lift to the calibrated horizon, so acceptance rates
    differ per arm the way real capability differences would. Token profiles and
    supervision events are **copied from the base receipts** (the quote
    convention: same work profile, different price/horizon). Success draws use a
    model-keyed RNG stream, deterministic per seed.
    """
    factor = MODEL_HORIZON_FACTOR.get(model, DEFAULT_HORIZON_FACTOR)
    replayed: list[dict[str, Any]] = []
    for base in receipts:
        arm = str(base["arm"])
        duration = float(base["human_duration_min"])
        horizon = pilot.SIM_HORIZON_MIN[arm] * factor
        p_success = 1.0 / (1.0 + math.exp((duration - horizon) / pilot.SIM_SLOPE_MIN))
        rng = random.Random(f"{seed}|{base['task_id']}|{arm}|{model}")
        success = rng.random() < p_success
        if success:
            wall_time = max(20.0, rng.uniform(0.30, 0.85) * duration * 60.0)
        else:
            wall_time = min(max(900.0, 4.0 * duration * 60.0), 7200.0)
        replayed.append(
            {
                **base,
                "model": model,
                "success": bool(success),
                "wall_time_sec": round(wall_time, 1),
                "replay": {"basis": "dry-run-horizon-factor", "horizon_factor": factor},
            }
        )
    return replayed


# --------------------------------------------------------------------------
# Per-arm statistics
# --------------------------------------------------------------------------


def _attempt_cost_map(receipts: list[dict[str, Any]], rates: dict[str, float]) -> dict[int, float]:
    return {idx: pilot.token_cost_usd(int(r["tokens_in"]), int(r["tokens_out"]), rates)
            for idx, r in enumerate(receipts)}


def compute_api_arm(
    arm: str,
    receipts: list[dict[str, Any]],
    rates: dict[str, float],
    *,
    basis: str,
) -> dict[str, Any]:
    """Economics for a token-billed API arm (or the $0 local arm)."""
    n_attempts = len(receipts)
    n_accepted = sum(1 for r in receipts if r["success"])
    total_cost, tokens_in, tokens_out = api_arm_cost_usd(receipts, rates)
    costs = _attempt_cost_map(receipts, rates)
    accepted_cost = sum(c for i, c in costs.items() if receipts[i]["success"])
    repair_receipts = [i for i, r in enumerate(receipts) if int(r.get("repair_events", 0)) > 0]
    escalated = [i for i, r in enumerate(receipts) if int(r.get("rotation_events", 0)) > 0]
    overhead = supervision_overhead(receipts)
    overhead_cost = pilot.token_cost_usd(overhead["tokens_in"], overhead["tokens_out"], rates)
    hours = sum(float(r["wall_time_sec"]) for r in receipts) / 3600.0
    return {
        "arm": arm,
        "kind": "api",
        "basis": basis,
        "n_attempts": n_attempts,
        "n_accepted": n_accepted,
        "accept_rate": safe_rate(n_accepted, n_attempts),
        "total_cost_usd": round(total_cost, 6),
        "cost_per_accepted_task_usd": safe_cost_per_accepted(total_cost, n_accepted),
        "cost_per_attempt_usd": safe_cost_per_accepted(total_cost, n_attempts),
        "accepted_attempt_cost_usd": round(accepted_cost, 6),
        "failed_attempt_cost_usd": round(total_cost - accepted_cost, 6),
        "cash_overage_usd": None,
        "amortized_entitlement_usd": None,
        "entitlement_bands": None,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "wall_time_hours": round(hours, 4),
        "n_repair_loop_attempts": len(repair_receipts),
        "spend_on_repair_loop_attempts_usd": round(sum(costs[i] for i in repair_receipts), 6),
        "n_escalated_attempts": len(escalated),
        "escalation_rate": safe_rate(len(escalated), n_attempts),
        "spend_on_escalated_attempts_usd": round(sum(costs[i] for i in escalated), 6),
        "review_events_total": sum(int(r.get("review_events", 0)) for r in receipts),
        "repair_events_total": sum(int(r.get("repair_events", 0)) for r in receipts),
        "rotation_events_total": sum(int(r.get("rotation_events", 0)) for r in receipts),
        "supervision_overhead": {
            **overhead,
            "cost_usd": round(overhead_cost, 6),
            "note": "matched vanilla/wolfepack pairs; 0 pairs = not measurable",
        },
    }


def compute_cloud_pup_arm(
    receipts: list[dict[str, Any]],
    starter_params: dict[str, float],
    *,
    basis: str,
) -> dict[str, Any]:
    """Economics for the Cloud Pup Starter arm: hours entitlement, two bands.

    Acceptance/attempts come from the supplied receipts (dry-run replay or the
    observed cohort); **cost** is purely the entitlement model over wall-time
    hours — failed attempts burn entitlement hours too, so they are inside the
    numerator, while the denominator counts only accepted tasks.
    """
    n_attempts = len(receipts)
    n_accepted = sum(1 for r in receipts if r["success"])
    hours = sum(float(r["wall_time_sec"]) for r in receipts) / 3600.0
    bands = cloud_pup_bands(hours, starter_params)
    headline = bands[0]  # nominal band headlines; the utilization band rides alongside
    tokens_in = sum(int(r["tokens_in"]) for r in receipts)
    tokens_out = sum(int(r["tokens_out"]) for r in receipts)
    accepted_hours = sum(float(r["wall_time_sec"]) for r in receipts if r["success"]) / 3600.0
    repair_hours = sum(
        float(r["wall_time_sec"]) for r in receipts if int(r.get("repair_events", 0)) > 0
    ) / 3600.0
    escalated = [r for r in receipts if int(r.get("rotation_events", 0)) > 0]
    escalation_hours = sum(float(r["wall_time_sec"]) for r in escalated) / 3600.0
    overhead = supervision_overhead(receipts)
    return {
        "arm": ARM_CLOUD_PUP,
        "kind": "entitlement",
        "basis": basis,
        "n_attempts": n_attempts,
        "n_accepted": n_accepted,
        "accept_rate": safe_rate(n_accepted, n_attempts),
        "total_cost_usd": headline["total_economic_cost_usd"],
        "cost_per_accepted_task_usd": safe_cost_per_accepted(
            headline["total_economic_cost_usd"], n_accepted
        ),
        "cost_per_attempt_usd": safe_cost_per_accepted(
            headline["total_economic_cost_usd"], n_attempts
        ),
        "cash_overage_usd": headline["cash_overage_usd"],
        "amortized_entitlement_usd": headline["amortized_entitlement_usd"],
        "entitlement_bands": bands,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "wall_time_hours": round(hours, 4),
        "accepted_attempt_hours": round(accepted_hours, 4),
        "failed_attempt_hours": round(hours - accepted_hours, 4),
        "n_repair_loop_attempts": sum(1 for r in receipts if int(r.get("repair_events", 0)) > 0),
        "spend_on_repair_loop_hours": round(repair_hours, 4),
        "n_escalated_attempts": len(escalated),
        "escalation_rate": safe_rate(len(escalated), n_attempts),
        "spend_on_escalated_hours": round(escalation_hours, 4),
        "review_events_total": sum(int(r.get("review_events", 0)) for r in receipts),
        "repair_events_total": sum(int(r.get("repair_events", 0)) for r in receipts),
        "rotation_events_total": sum(int(r.get("rotation_events", 0)) for r in receipts),
        "supervision_overhead": {
            **overhead,
            "cost_usd": None,
            "note": "token overhead reported for cross-reference; entitlement cost is hours-based",
        },
    }


# --------------------------------------------------------------------------
# Quality parity gate
# --------------------------------------------------------------------------


def quality_reference_arm(arms: list[dict[str, Any]]) -> str:
    """The arm with the best acceptance rate (deterministic tie-break: alphabetical)."""

    def _rate(arm: dict[str, Any]) -> float:
        return arm["accept_rate"] if arm["accept_rate"] is not None else -1.0

    top_rate = max(_rate(arm) for arm in arms)
    return sorted(arm["arm"] for arm in arms if _rate(arm) == top_rate)[0]


def apply_parity_gate(
    arms: list[dict[str, Any]],
    *,
    tolerance_pp: float,
    reference: str | None = None,
) -> str:
    """Annotate every arm with its quality-parity delta vs the reference arm.

    ``quality_parity_delta_pp`` is the arm's acceptance rate minus the reference
    arm's, in percentage points. An arm outside ``±tolerance_pp`` is marked
    ``quality_parity_ok: false`` / ``comparable: false``: its cost per accepted
    task is still reported, but it must not be read as the price of *equivalent*
    work (a low-quality arm's accepted set is survivorship-biased toward easy
    tasks). Returns the reference arm name.
    """
    if reference is None:
        reference = quality_reference_arm(arms)
    names = {a["arm"] for a in arms}
    if reference not in names:
        raise PilotError(f"quality reference arm {reference!r} is not in the cohort ({sorted(names)})")
    ref = next(a for a in arms if a["arm"] == reference)
    ref_rate = ref["accept_rate"] if ref["accept_rate"] is not None else 0.0
    for arm in arms:
        rate = arm["accept_rate"] if arm["accept_rate"] is not None else 0.0
        delta_pp = (rate - ref_rate) * 100.0
        arm["quality_parity_delta_pp"] = round(delta_pp, 2)
        arm["quality_parity_ok"] = abs(delta_pp) <= tolerance_pp
        arm["comparable"] = bool(arm["quality_parity_ok"])
    return reference


# --------------------------------------------------------------------------
# Comparison orchestration
# --------------------------------------------------------------------------


def load_starter_params(path: pathlib.Path | str) -> dict[str, float]:
    """Load + validate the ``cloud_pup_starter:`` section of the prices YAML."""
    p = pathlib.Path(path)
    if not p.exists():
        raise PilotError(f"price file not found: {p}")
    doc = pilot.parse_simple_yaml(p.read_text(encoding="utf-8"))
    section = doc.get("cloud_pup_starter")
    if not isinstance(section, dict) or not section:
        raise PilotError(f"price file {p} must define a non-empty 'cloud_pup_starter:' section")
    params: dict[str, float] = {}
    for key in STARTER_REQUIRED_KEYS:
        val = section.get(key)
        if not isinstance(val, (int, float)) or isinstance(val, bool) or val < 0:
            raise PilotError(f"cloud_pup_starter.{key} must be a non-negative number")
        params[key] = float(val)
    if params["included_hours_per_month"] <= 0:
        raise PilotError("cloud_pup_starter.included_hours_per_month must be > 0")
    if not 0.0 < params["utilization_band"] <= 1.0:
        raise PilotError("cloud_pup_starter.utilization_band must be in (0, 1]")
    return params


def _frontier_quote_models(
    prices: dict[str, dict[str, float]], observed_models: set[str]
) -> list[str]:
    """Priced (non-$0) models in the price table that the cohort did not observe."""
    return sorted(
        model
        for model, rates in prices.items()
        if (rates["input_per_mtok"] > 0 or rates["output_per_mtok"] > 0)
        and model not in observed_models
    )


def compare_cost_arms(
    *,
    base_receipts: list[dict[str, Any]],
    prices: dict[str, dict[str, float]],
    starter_params: dict[str, float],
    mode: str,
    seed: int = DEFAULT_SEED,
    quote_frontier: bool = False,
    parity_tolerance_pp: float = DEFAULT_PARITY_TOLERANCE_PP,
    quality_reference: str | None = None,
    cohort_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the side-by-side cost-per-accepted-task comparison.

    ``base_receipts`` are the cohort's receipts (dry-run simulator output or a
    real ``$0 local-basalt`` export). Returns the full result dict consumed by
    :func:`format_report` and ``--json``. Raises :class:`PilotError` on unusable
    input (no verified receipts, unknown model, bad parity config).
    """
    if mode not in ("dry-run", "receipts"):
        raise PilotError(f"unknown comparison mode: {mode!r}")
    if parity_tolerance_pp < 0:
        raise PilotError("parity tolerance must be >= 0 percentage points")

    buckets = split_by_integrity(base_receipts)
    verified = buckets["verified"]
    if not verified:
        raise PilotError(
            "no verified receipts: every receipt is tampered/skipped — "
            "cost economics require at least one graded-verified attempt"
        )

    observed_models = sorted({str(r["model"]) for r in verified})
    for model in observed_models:
        if model not in prices:
            raise PilotError(
                f"receipt model {model!r} has no entry in the price table; "
                "add it to frontier_prices.yaml before comparing"
            )

    arms: list[dict[str, Any]] = []

    # 1) Observed arms — one per model present in the receipts.
    observed_basis = "observed-dry-run" if mode == "dry-run" else "observed"
    for model in observed_models:
        model_receipts = [r for r in verified if str(r["model"]) == model]
        arms.append(
            compute_api_arm(model, model_receipts, prices[model], basis=observed_basis)
        )

    # 2) Cloud Pup Starter arm — always present (entitlement model, never a
    #    paid API call). Dry-run replays frontier-class horizons; receipts mode
    #    models the entitlement over the observed wall-time hours.
    if mode == "dry-run":
        pup_receipts = replay_receipts(verified, model=ARM_CLOUD_PUP, seed=seed)
        pup_basis = "modeled-replay"
    else:
        pup_receipts = verified
        pup_basis = "modeled-entitlement"
    arms.append(compute_cloud_pup_arm(pup_receipts, starter_params, basis=pup_basis))

    # 3) Frontier API quote arms (only with --quote-frontier; never executed).
    if quote_frontier:
        for model in _frontier_quote_models(prices, set(observed_models)):
            if mode == "dry-run":
                arm_receipts = replay_receipts(verified, model=model, seed=seed)
                basis = "modeled-replay"
            else:
                arm_receipts = verified
                basis = "modeled-quote"
            arms.append(compute_api_arm(model, arm_receipts, prices[model], basis=basis))

    reference = apply_parity_gate(
        arms, tolerance_pp=parity_tolerance_pp, reference=quality_reference
    )

    n_tasks = len({str(r["task_id"]) for r in verified})
    cohort = {
        "n_tasks": n_tasks,
        "n_receipts": len(verified),
        "arms": sorted({str(r["arm"]) for r in verified}),
        "observed_models": observed_models,
        "mode": mode,
    }
    if cohort_meta:
        cohort.update(cohort_meta)

    warnings: list[str] = []
    if n_tasks < pilot.SMALL_SAMPLE_N:
        warnings.append(f"small sample (n={n_tasks} tasks): {pilot.SMALL_SAMPLE_NOTE}")
    if mode == "dry-run":
        warnings.append(DRY_RUN_SIMULATION_NOTE)
    else:
        warnings.append(RECEIPTS_MODE_NOTE)
    if buckets["tampered"]:
        warnings.append(
            f"grading integrity: {len(buckets['tampered'])} tampered receipt(s) excluded "
            "from all economics — CLI exits 2"
        )
    if buckets["skipped"]:
        warnings.append(f"{len(buckets['skipped'])} skipped receipt(s) excluded from all economics")
    for arm in arms:
        if not arm["quality_parity_ok"]:
            warnings.append(
                f"[{arm['arm']}] quality parity FAILED vs {reference} "
                f"(delta {arm['quality_parity_delta_pp']:+.1f} pp, tolerance "
                f"{parity_tolerance_pp:g} pp): not comparable as equivalent work"
            )
        if arm["cost_per_accepted_task_usd"] is None:
            warnings.append(f"[{arm['arm']}] {NO_ACCEPTED_NOTE}")

    return {
        "generated_utc": _utcnow(),
        "bead": "wp-oki",
        "extends": "wp-ua5 (METR time-horizon pilot)",
        "mode": mode,
        "seed": seed if mode == "dry-run" else None,
        "paid_calls_executed": 0,
        "authorization_required": True,
        "authorization_note": AUTHORIZATION_NOTE,
        "cohort": cohort,
        "integrity_counts": {
            "verified": len(verified),
            "tampered": len(buckets["tampered"]),
            "skipped": len(buckets["skipped"]),
        },
        "prices_usd_per_mtok": prices,
        "cloud_pup_starter_params": starter_params,
        "quality_reference_arm": reference,
        "parity_tolerance_pp": parity_tolerance_pp,
        "arms": arms,
        "small_sample_warning": n_tasks < pilot.SMALL_SAMPLE_N,
        "warnings": warnings,
        "methodology_doc": METHODOLOGY_DOC,
    }


def _dry_run_base_receipts(
    *,
    manifest_path: pathlib.Path | str,
    prices_path: pathlib.Path | str,
    seed: int,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Run the wp-ua5 pilot dry-run and return its receipts + cohort metadata."""
    pilot_result = pilot.run_pilot(
        manifest_path=manifest_path,
        prices_path=prices_path,
        arms=pilot.ARMS,
        model=pilot.DEFAULT_MODEL,
        dry_run=True,
        seed=seed,
        bootstrap=5,
        quote_frontier=False,
    )
    meta = {
        "source": "pilot.py dry-run simulator (wp-ua5)",
        "pin_status": pilot_result["plan"]["pin_status"],
        "placeholder_pin_field_count": pilot_result["plan"]["placeholder_pin_field_count"],
        "run_id": pilot_result["plan"]["run_id"],
    }
    return pilot_result["receipts"], meta


def run_comparison(
    *,
    receipts_path: pathlib.Path | str | None = None,
    manifest_path: pathlib.Path | str = DEFAULT_MANIFEST,
    prices_path: pathlib.Path | str = DEFAULT_PRICES,
    seed: int = DEFAULT_SEED,
    quote_frontier: bool = False,
    parity_tolerance_pp: float = DEFAULT_PARITY_TOLERANCE_PP,
    quality_reference: str | None = None,
    output_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Top-level entry point: load inputs, compare, (optionally) write artifacts.

    With ``receipts_path`` the cohort is the supplied real receipts; otherwise the
    safe dry-run cohort from ``pilot.py`` is used. Raises :class:`PilotError` on
    config/data problems (CLI exit 1).
    """
    prices = pilot.load_prices(prices_path)
    starter_params = load_starter_params(prices_path)

    if receipts_path is not None:
        mode = "receipts"
        base_receipts = load_receipts(receipts_path)
        cohort_meta = {"source": str(receipts_path)}
    else:
        mode = "dry-run"
        base_receipts, cohort_meta = _dry_run_base_receipts(
            manifest_path=manifest_path, prices_path=prices_path, seed=seed
        )

    result = compare_cost_arms(
        base_receipts=base_receipts,
        prices=prices,
        starter_params=starter_params,
        mode=mode,
        seed=seed,
        quote_frontier=quote_frontier,
        parity_tolerance_pp=parity_tolerance_pp,
        quality_reference=quality_reference,
        cohort_meta=cohort_meta,
    )
    result["summary"] = {
        "exit_code": EXIT_INTEGRITY if result["integrity_counts"]["tampered"] else EXIT_OK,
        "n_arms": len(result["arms"]),
        "canonical_arms_present": [a for a in CANONICAL_ARMS if a in {x["arm"] for x in result["arms"]}],
    }
    if output_dir is not None:
        out = pathlib.Path(output_dir)
        _write_json(out / "cost_comparison.json", result)
        result["artifacts_dir"] = str(out)
    return result


# --------------------------------------------------------------------------
# Reporting
# --------------------------------------------------------------------------


def _money(value: float | None) -> str:
    return "n/a" if value is None else f"${value:,.4f}"


def _cpt(value: float | None) -> str:
    return "n/a (0 accepted)" if value is None else f"${value:,.6f}"


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:.1f}%"


def format_report(result: dict[str, Any]) -> str:
    """Human/Markdown report: one economics table, one supervision table, warnings."""
    cohort = result["cohort"]
    lines = [
        "# Cost per accepted task — Cloud Pup vs frontier APIs (wp-oki)",
        "",
        f"- mode: **{result['mode']}**"
        + (f" | seed: {result['seed']}" if result["seed"] is not None else "")
        + f" | cohort: {cohort['n_tasks']} tasks x {len(cohort['arms'])} arms = "
        f"{cohort['n_receipts']} verified receipts",
        f"- source: {cohort.get('source', 'n/a')}",
        f"- integrity: {result['integrity_counts']['verified']} verified, "
        f"{result['integrity_counts']['tampered']} tampered, "
        f"{result['integrity_counts']['skipped']} skipped (excluded)",
        f"- **paid calls executed: {result['paid_calls_executed']}** | {result['authorization_note']}",
        f"- quality reference: `{result['quality_reference_arm']}` | parity tolerance: "
        f"{result['parity_tolerance_pp']:g} pp",
        f"- methodology: `{result['methodology_doc']}`",
        "",
        "## Economics (cost per accepted task folds in failed attempts, rework/repair loops,",
        "escalation and review-token supervision; cash overage and amortized entitlement are",
        "reported separately for the Cloud Pup arm)",
        "",
        "| Arm | Basis | Attempts | Accepted | Accept % | Total cost | $ / accepted task | Cash overage | Amortized entitlement | Parity Δpp | Comparable |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    for arm in result["arms"]:
        if arm["kind"] == "entitlement":
            for band in arm["entitlement_bands"] or []:
                lines.append(
                    f"| {arm['arm']} · {band['band']} ({band['included_hours']:g}h) "
                    f"| {arm['basis']} | {arm['n_attempts']} | {arm['n_accepted']} "
                    f"| {_pct(arm['accept_rate'])} | {_money(band['total_economic_cost_usd'])} "
                    f"| {_cpt(safe_cost_per_accepted(band['total_economic_cost_usd'], arm['n_accepted']))} "
                    f"| {_money(band['cash_overage_usd'])} | {_money(band['amortized_entitlement_usd'])} "
                    f"| {arm['quality_parity_delta_pp']:+.1f} "
                    f"| {'yes' if arm['comparable'] else '**NO**'} |"
                )
        else:
            lines.append(
                f"| {arm['arm']} | {arm['basis']} | {arm['n_attempts']} | {arm['n_accepted']} "
                f"| {_pct(arm['accept_rate'])} | {_money(arm['total_cost_usd'])} "
                f"| {_cpt(arm['cost_per_accepted_task_usd'])} | — | — "
                f"| {arm['quality_parity_delta_pp']:+.1f} "
                f"| {'yes' if arm['comparable'] else '**NO**'} |"
            )
    lines += [
        "",
        "## Supervision & quality accounting",
        "",
        "| Arm | Review events | Repair-loop attempts | Escalation rate | Failed-attempt cost | Supervision overhead (review/repair/rotation tokens) |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm in result["arms"]:
        overhead = arm.get("supervision_overhead") or {}
        overhead_cost = overhead.get("cost_usd")
        lines.append(
            f"| {arm['arm']} | {arm['review_events_total']} "
            f"| {arm['n_repair_loop_attempts']} "
            f"| {_pct(arm['escalation_rate'])} "
            f"| {_money(arm.get('failed_attempt_cost_usd'))} "
            f"| {overhead['tokens_in'] + overhead['tokens_out']} tokens"
            + (f" ({_money(overhead_cost)})" if overhead_cost is not None else "")
            + f" [{overhead.get('matched_pairs', 0)} matched pairs] |"
        )
    if result["warnings"]:
        lines += ["", "## Warnings", ""]
        lines += [f"- {w}" for w in result["warnings"]]
    if result.get("artifacts_dir"):
        lines += ["", f"Artifacts: `{result['artifacts_dir']}`"]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


class _ComparisonArgumentParser(argparse.ArgumentParser):
    """argparse that raises :class:`PilotError` so usage errors exit 1."""

    def error(self, message: str) -> Any:  # noqa: D102
        raise PilotError(message)


def build_parser() -> _ComparisonArgumentParser:
    parser = _ComparisonArgumentParser(
        prog="cost_comparison.py",
        description=(
            "Cost per accepted task: Cloud Pup Starter vs frontier API arms (Bead wp-oki). "
            "Extends the wp-ua5 METR pilot; zero spend by default."
        ),
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="explicit safe dry-run (also the default mode; zero spend, zero network)")
    parser.add_argument("--receipts", default=None,
                        help="analyze a real cohort instead: JSONL or pilot receipts.json path ($0 local-basalt export)")
    parser.add_argument("--quote-frontier", action="store_true",
                        help="include the frontier API arms as pre-execution quotes (never runs a paid call)")
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST), help="path to tasks_manifest.json (dry-run mode)")
    parser.add_argument("--prices", default=str(DEFAULT_PRICES), help="path to frontier_prices.yaml")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"dry-run determinism seed (default: {DEFAULT_SEED})")
    parser.add_argument("--parity-tolerance", type=float, default=DEFAULT_PARITY_TOLERANCE_PP,
                        help=f"quality-parity gate tolerance in percentage points (default: {DEFAULT_PARITY_TOLERANCE_PP:g})")
    parser.add_argument("--quality-reference", default=None,
                        help="arm used as the quality-parity reference (default: best acceptance rate)")
    parser.add_argument("--output-dir", default=None, help="directory for the cost_comparison.json artifact")
    parser.add_argument("--json", action="store_true", help="print the full machine-readable result instead of the Markdown report")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.dry_run and args.receipts:
            raise PilotError("--dry-run and --receipts are mutually exclusive (dry-run is the default safe mode)")
        result = run_comparison(
            receipts_path=args.receipts,
            manifest_path=args.manifest,
            prices_path=args.prices,
            seed=args.seed,
            quote_frontier=args.quote_frontier,
            parity_tolerance_pp=args.parity_tolerance,
            quality_reference=args.quality_reference,
            output_dir=args.output_dir,
        )
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(format_report(result))
        return int(result["summary"]["exit_code"])
    except PilotError as exc:
        print(f"cost-comparison: error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except KeyboardInterrupt:
        print("cost-comparison: interrupted", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())