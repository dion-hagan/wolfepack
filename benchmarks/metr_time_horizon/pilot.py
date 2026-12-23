#!/usr/bin/env python3
"""METR-style time-horizon evaluation pilot for WolfePack (Bead wp-ua5 / brg_679e9208b3).

A reusable, hermetic pilot harness that measures how *long* tasks a model can
complete reliably — the METR "time horizon" idea: fit a logistic curve of task
success against expert-calibrated human task durations and report the 50% and
80% time horizons (t50 / t80) with bootstrap confidence intervals.

Design constraints (hard):

* **Benign software-engineering tasks only.** The pinned manifest
  (``tasks_manifest.json``) excludes every dangerous-capability category; the
  validator rejects any task whose category is not explicitly allowed or that
  appears on the exclusion list.
* **Zero spend by default.** The pilot runs in dry-run mode unless ``--live``
  is passed *and* a ``--runner-command`` adapter is supplied. Dry-run exercises
  the full orchestration (planning, matched arms, grading-integrity checks,
  artifact schema, horizon fit, frontier cost quote) with a deterministic
  simulator and no network, no subprocesses and no model calls.
* **``--quote-frontier`` never executes a paid call.** It multiplies the token
  profiles already in the receipts by the price table in
  ``frontier_prices.yaml``. Explicit CEO authorization is required before any
  live frontier spend.
* **Stdlib only.** Python 3.11+, no third-party imports, LF line endings.
* **Never an official METR score.** Any fit over fewer than 20 tasks carries
  ``small_sample_warning: true`` and must never be represented as an official
  METR leaderboard result. Runs whose pin metadata still carries
  ``PLACEHOLDER-`` values are reported ``pin_status: pending``.

Grading integrity (two layers):

1. *Pin-time*: every task's ``grading`` block is hashed (canonical JSON SHA-256)
   and pinned as ``grading_sha256`` in the manifest. If the live grading block
   no longer hashes to the pin, that task's receipts are marked ``tampered``.
   Re-pin intentionally with ``--rehash`` after a reviewed grading change.
2. *Run-time*: the manifest file's SHA-256 is snapshotted at plan time and
   re-checked at grading time; any mid-run mutation marks every receipt
   ``tampered``.

Any ``tampered`` receipt makes the CLI exit with code 2 (integrity failure).
Exit codes: ``0`` success, ``1`` config/usage/manifest error, ``2`` integrity.

Usage::

    # Safe default: full dry-run orchestration, zero spend, both matched arms
    python benchmarks/metr_time_horizon/pilot.py --dry-run --arm both --quote-frontier

    # $0 local-basalt cohort through a live runner adapter (CEO-authorized spend
    # only for frontier models; local-basalt is $0):
    python benchmarks/metr_time_horizon/pilot.py --live --runner-command "<adapter cmd>"

See docs/benchmarks/metr-time-horizon-pilot.md for the full protocol.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pathlib
import random
import subprocess
import sys
from datetime import datetime, timezone
from typing import Any

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_INTEGRITY = 2

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DEFAULT_MANIFEST = REPO_ROOT / "benchmarks" / "metr_time_horizon" / "tasks_manifest.json"
DEFAULT_PRICES = REPO_ROOT / "benchmarks" / "metr_time_horizon" / "frontier_prices.yaml"
DEFAULT_MODEL = "local-basalt"
DEFAULT_SEED = 20261223
DEFAULT_RUNNER_TIMEOUT = 3600

ARMS = ("vanilla", "wolfepack")
SMALL_SAMPLE_N = 20
BOOTSTRAP_RESAMPLES = 200
LN4 = math.log(4.0)  # t80 = t50 + s * ln(4) for the logistic curve

SMALL_SAMPLE_NOTE = (
    "n < 20 tasks: pilot-scale estimate only — bootstrap CIs are wide and this "
    "fit must NEVER be represented as an official METR leaderboard score."
)

GRADING_INTEGRITY_VALUES = ("verified", "tampered", "skipped")

#: Exact per-task receipt schema (Bead wp-ua5 deliverable).
RECEIPT_REQUIRED_FIELDS = (
    "task_id",
    "arm",
    "model",
    "human_duration_min",
    "success",
    "wall_time_sec",
    "tokens_in",
    "tokens_out",
    "estimated_cost_usd",
    "interventions",
    "review_events",
    "repair_events",
    "rotation_events",
    "grading_integrity",
    "manifest_commit",
)

REQUIRED_TOP_LEVEL = ("manifest_version", "manifest_commit", "suite_pin", "safety", "evaluation_design", "tasks")
SUITE_PIN_REQUIRED = ("source_suite", "suite_version", "inspect_ai_version", "hawk_commit")
TASK_PIN_REQUIRED = ("source_suite", "source_task_id", "commit", "version")
DIFFICULTY_BANDS = ("micro", "small", "medium", "large")

# Dry-run simulator constants — illustrative shapes for orchestration testing,
# NOT measured model capability. The wolfepack arm simulates a supervision lift
# (review/repair/rotation events) on top of the vanilla horizon.
SIM_HORIZON_MIN = {"vanilla": 35.0, "wolfepack": 75.0}
SIM_SLOPE_MIN = 45.0
SIM_TOKENS_IN_BASE = 40_000.0
SIM_TOKENS_IN_PER_MIN = 1_200.0
SIM_TOKENS_OUT_BASE = 4_000.0
SIM_TOKENS_OUT_PER_MIN = 260.0
SIM_ARM_FACTOR_IN = {"vanilla": 1.0, "wolfepack": 1.4}
SIM_ARM_FACTOR_OUT = {"vanilla": 1.0, "wolfepack": 1.25}

ARTIFACT_NAMES = (
    "run_manifest.json",
    "receipts.json",
    "horizon_fit.json",
    "summary.json",
    "frontier_cost_quote.json",
)


class PilotError(Exception):
    """Configuration / usage / manifest error -> CLI exit code 1."""


# --------------------------------------------------------------------------
# Hashing helpers
# --------------------------------------------------------------------------


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_json(obj: Any) -> str:
    """Canonical-JSON SHA-256 (sorted keys, compact separators)."""
    canon = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return sha256_hex(canon)


def sha256_file(path: pathlib.Path | str) -> str | None:
    """SHA-256 of a file's bytes; ``None`` when the file does not exist."""
    p = pathlib.Path(path)
    if not p.exists():
        return None
    return sha256_hex(p.read_bytes())


def grading_block_hash(grading: dict[str, Any]) -> str:
    """The pinned integrity hash of a task's grading block."""
    return sha256_json(grading)


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# Minimal YAML subset parser (stdlib-only pricing config)
# --------------------------------------------------------------------------


def _coerce_scalar(text: str) -> Any:
    low = text.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "none", "~", ""):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse the flat indented-mapping YAML subset used by ``frontier_prices.yaml``.

    Supports ``#`` comments, ``key:`` mapping opens, two-or-more-space nested
    mappings and scalar values (int / float / bool / null / quoted or bare
    strings). Not a general YAML parser — deliberately, so the pilot stays
    stdlib-only. Values containing ``#`` are not supported.
    """
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if "\t" in line[: len(line) - len(line.lstrip())]:
            raise PilotError(f"prices YAML line {lineno}: tabs in indentation are not supported")
        indent = len(line) - len(line.lstrip(" "))
        key, sep, val = line.strip().partition(":")
        if not sep:
            raise PilotError(f"prices YAML line {lineno}: expected 'key: value', got {line.strip()!r}")
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        val = val.strip()
        if val == "":
            child: dict[str, Any] = {}
            parent[key.strip()] = child
            stack.append((indent, child))
        else:
            parent[key.strip()] = _coerce_scalar(val)
    return root


def load_prices(path: pathlib.Path | str) -> dict[str, dict[str, float]]:
    """Load and validate the frontier price table (USD per 1M tokens)."""
    p = pathlib.Path(path)
    if not p.exists():
        raise PilotError(f"price file not found: {p}")
    try:
        doc = parse_simple_yaml(p.read_text(encoding="utf-8"))
    except PilotError:
        raise
    except Exception as exc:  # noqa: BLE001 - surface any parse failure as config error
        raise PilotError(f"cannot parse price file {p}: {exc}") from exc
    prices = doc.get("prices")
    if not isinstance(prices, dict) or not prices:
        raise PilotError(f"price file {p} must define a non-empty 'prices:' mapping")
    out: dict[str, dict[str, float]] = {}
    for model, rates in prices.items():
        if not isinstance(rates, dict):
            raise PilotError(f"prices.{model} must be a mapping")
        clean: dict[str, float] = {}
        for key in ("input_per_mtok", "output_per_mtok"):
            val = rates.get(key)
            if not isinstance(val, (int, float)) or isinstance(val, bool) or val < 0:
                raise PilotError(f"prices.{model}.{key} must be a non-negative number")
            clean[key] = float(val)
        cache = rates.get("cache_read_per_mtok", 0.0)
        if not isinstance(cache, (int, float)) or isinstance(cache, bool) or cache < 0:
            raise PilotError(f"prices.{model}.cache_read_per_mtok must be a non-negative number")
        clean["cache_read_per_mtok"] = float(cache)
        out[str(model)] = clean
    return out


def token_cost_usd(tokens_in: int, tokens_out: int, rates: dict[str, float]) -> float:
    """Uncached input + output cost. Cache-read discounts are intentionally
    ignored so quotes stay a conservative upper bound."""
    return tokens_in * rates["input_per_mtok"] / 1_000_000 + tokens_out * rates["output_per_mtok"] / 1_000_000


# --------------------------------------------------------------------------
# Manifest loading & validation
# --------------------------------------------------------------------------


def load_manifest(path: pathlib.Path | str) -> dict[str, Any]:
    p = pathlib.Path(path)
    if not p.exists():
        raise PilotError(f"task manifest not found: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PilotError(f"task manifest {p} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PilotError(f"task manifest {p} must be a JSON object")
    return data


def validate_manifest(manifest: dict[str, Any]) -> list[str]:
    """Structural + safety validation. Returns a list of human-readable errors
    (empty == valid). Pin/hash *mismatches* are not errors here — they are
    grading-integrity findings handled by :func:`grading_mismatches`."""
    errors: list[str] = []
    for key in REQUIRED_TOP_LEVEL:
        if key not in manifest or manifest[key] in (None, "", [], {}):
            errors.append(f"missing or empty top-level key: {key}")
    if errors:
        return errors

    pin = manifest["suite_pin"]
    if not isinstance(pin, dict):
        errors.append("suite_pin must be an object")
    else:
        for key in SUITE_PIN_REQUIRED:
            val = pin.get(key)
            if not isinstance(val, str) or not val.strip():
                errors.append(f"suite_pin.{key} must be a non-empty string")
    if not isinstance(manifest["manifest_commit"], str) or not manifest["manifest_commit"].strip():
        errors.append("manifest_commit must be a non-empty string")

    safety = manifest["safety"]
    allowed = safety.get("allowed_categories") if isinstance(safety, dict) else None
    excluded = safety.get("excluded_categories") if isinstance(safety, dict) else None
    if not isinstance(allowed, list) or not allowed or not all(isinstance(c, str) for c in allowed):
        errors.append("safety.allowed_categories must be a non-empty list of strings")
        allowed = []
    if not isinstance(excluded, list) or not excluded or not all(isinstance(c, str) for c in excluded):
        errors.append("safety.excluded_categories must be a non-empty list of strings")
        excluded = []

    design = manifest["evaluation_design"]
    if not isinstance(design, dict):
        errors.append("evaluation_design must be an object")
    elif design.get("small_sample_threshold") != SMALL_SAMPLE_N:
        errors.append(f"evaluation_design.small_sample_threshold must equal {SMALL_SAMPLE_N}")

    tasks = manifest["tasks"]
    if not isinstance(tasks, list) or not tasks:
        errors.append("tasks must be a non-empty list")
        return errors

    seen: set[str] = set()
    for i, task in enumerate(tasks):
        if not isinstance(task, dict):
            errors.append(f"tasks[{i}] must be an object")
            continue
        tid = task.get("task_id")
        if not isinstance(tid, str) or not tid.strip():
            errors.append(f"tasks[{i}].task_id must be a non-empty string")
            continue
        if tid in seen:
            errors.append(f"duplicate task_id: {tid}")
        seen.add(tid)

        category = task.get("category")
        if not isinstance(category, str):
            errors.append(f"{tid}: category must be a string")
        elif category not in allowed:
            errors.append(f"{tid}: category '{category}' is not in safety.allowed_categories")
        elif category in excluded:
            errors.append(f"{tid}: category '{category}' is excluded by the safety policy")

        duration = task.get("human_duration_min")
        if (
            not isinstance(duration, (int, float))
            or isinstance(duration, bool)
            or not math.isfinite(duration)
            or duration <= 0
        ):
            errors.append(f"{tid}: human_duration_min must be a positive finite number")

        if task.get("difficulty_band") not in DIFFICULTY_BANDS:
            errors.append(f"{tid}: difficulty_band must be one of {list(DIFFICULTY_BANDS)}")

        calibration = task.get("human_calibration")
        if not isinstance(calibration, dict) or not calibration:
            errors.append(f"{tid}: human_calibration must be a non-empty object")

        task_pin = task.get("pin")
        if not isinstance(task_pin, dict):
            errors.append(f"{tid}: pin must be an object")
        else:
            for key in TASK_PIN_REQUIRED:
                val = task_pin.get(key)
                if not isinstance(val, str) or not val.strip():
                    errors.append(f"{tid}: pin.{key} must be a non-empty string")

        grading = task.get("grading")
        if not isinstance(grading, dict) or not grading:
            errors.append(f"{tid}: grading must be a non-empty object")
        else:
            checker = grading.get("checker")
            if not isinstance(checker, str) or not checker.strip():
                errors.append(f"{tid}: grading.checker must be a non-empty string")
            threshold = grading.get("pass_threshold")
            if (
                not isinstance(threshold, (int, float))
                or isinstance(threshold, bool)
                or not (0 < threshold <= 1)
            ):
                errors.append(f"{tid}: grading.pass_threshold must be in (0, 1]")

        digest = task.get("grading_sha256")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            errors.append(f"{tid}: grading_sha256 must be a 64-char lowercase hex digest")

    return errors


def grading_mismatches(manifest: dict[str, Any]) -> list[str]:
    """Task ids whose live ``grading`` block no longer hashes to the pinned
    ``grading_sha256`` (pin-time tamper detection, layer 1)."""
    mismatches: list[str] = []
    for task in manifest.get("tasks", []):
        if not isinstance(task, dict):
            continue
        grading = task.get("grading")
        pinned = task.get("grading_sha256")
        if isinstance(grading, dict) and grading and isinstance(pinned, str):
            if grading_block_hash(grading) != pinned:
                mismatches.append(str(task.get("task_id", "<unknown>")))
    return mismatches


def collect_placeholder_fields(manifest: dict[str, Any]) -> list[str]:
    """JSON-pointer-ish paths of every string value still carrying a
    ``PLACEHOLDER-`` prefix (pin status is ``pending`` while any exist)."""
    found: list[str] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, val in node.items():
                walk(val, f"{path}.{key}" if path else str(key))
        elif isinstance(node, list):
            for i, val in enumerate(node):
                walk(val, f"{path}[{i}]")
        elif isinstance(node, str) and node.startswith("PLACEHOLDER-"):
            found.append(path)

    walk(manifest, "")
    return found


def rehash_manifest(path: pathlib.Path | str) -> int:
    """Re-pin every task's ``grading_sha256`` from its live grading block
    (intentional re-pin after a reviewed grading change). Returns task count."""
    p = pathlib.Path(path)
    manifest = load_manifest(p)
    tasks = manifest.get("tasks")
    if not isinstance(tasks, list) or not tasks:
        raise PilotError(f"manifest {p} has no tasks to re-pin")
    for task in tasks:
        if not isinstance(task, dict) or not isinstance(task.get("grading"), dict):
            raise PilotError(f"manifest {p} contains a task without a grading block")
        task["grading_sha256"] = grading_block_hash(task["grading"])
    _write_json(p, manifest)
    return len(tasks)


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------


def _split_command(text: str) -> list[str]:
    """Minimal shell-like splitter for ``--runner-command``: honours double
    quotes, no backslash escapes (Windows paths pass through untouched)."""
    tokens: list[str] = []
    current: list[str] = []
    in_quotes = False
    for ch in text:
        if ch == '"':
            in_quotes = not in_quotes
        elif ch.isspace() and not in_quotes:
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        tokens.append("".join(current))
    if in_quotes:
        raise PilotError("--runner-command has unbalanced double quotes")
    if not tokens:
        raise PilotError("--runner-command is empty")
    return tokens


def plan_run(
    manifest: dict[str, Any],
    *,
    manifest_path: pathlib.Path | str,
    arms: tuple[str, ...] | list[str],
    model: str,
    seed: int,
    dry_run: bool,
    skip_grading: bool,
    runner_command: str | None = None,
    runner_timeout: int = DEFAULT_RUNNER_TIMEOUT,
) -> dict[str, Any]:
    """Build the run plan: every task x every arm, as matched pairs, with the
    manifest snapshot hash and per-task grading-integrity presets."""
    for arm in arms:
        if arm not in ARMS:
            raise PilotError(f"unknown arm: {arm!r} (expected one of {list(ARMS)})")
    if not dry_run and not runner_command:
        raise PilotError("--live requires --runner-command \"<adapter>\" (see the runner protocol in the module docstring)")

    manifest_path = pathlib.Path(manifest_path)
    manifest_sha = sha256_file(manifest_path)
    if manifest_sha is None:
        raise PilotError(f"manifest file vanished before planning: {manifest_path}")

    mismatches = set(grading_mismatches(manifest))
    entries: list[dict[str, Any]] = []
    for task in manifest["tasks"]:
        for arm in arms:
            entries.append(
                {
                    "task_id": task["task_id"],
                    "arm": arm,
                    "task": task,
                    "grading_sha256_pinned": task["grading_sha256"],
                    "integrity_preset": "tampered" if task["task_id"] in mismatches else "verified",
                }
            )

    placeholders = collect_placeholder_fields(manifest)
    return {
        "run_id": f"wp-ua5-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{seed}",
        "created_utc": _utcnow(),
        "seed": seed,
        "arms": list(arms),
        "model": model,
        "dry_run": dry_run,
        "skip_grading": skip_grading,
        "manifest_path": str(manifest_path),
        "manifest_sha256": manifest_sha,
        "manifest_commit": manifest["manifest_commit"],
        "pin_status": "pending" if placeholders else "pinned",
        "placeholder_pin_field_count": len(placeholders),
        "runner_command": runner_command if not dry_run else None,
        "runner_timeout_s": runner_timeout if not dry_run else None,
        "entries": entries,
    }


# --------------------------------------------------------------------------
# Runners: dry-run simulator and live adapter
# --------------------------------------------------------------------------


def _task_rng(seed: int, task_id: str, arm: str) -> random.Random:
    # random.Random seeds from str via sha512 -> stable across runs/platforms.
    return random.Random(f"{seed}|{task_id}|{arm}")


def dry_run_outcome(entry: dict[str, Any], plan: dict[str, Any], prices: dict[str, dict[str, float]]) -> dict[str, Any]:
    """Deterministic zero-spend simulation of one task x arm execution.

    Success probability falls with the calibrated human duration (a logistic
    time-horizon shape); the wolfepack arm simulates a supervision lift. The
    numbers are illustrative orchestration fixtures, NOT model measurements.
    """
    task = entry["task"]
    arm = entry["arm"]
    duration = float(task["human_duration_min"])
    rng = _task_rng(plan["seed"], task["task_id"], arm)

    horizon = SIM_HORIZON_MIN[arm]
    p_success = 1.0 / (1.0 + math.exp((duration - horizon) / SIM_SLOPE_MIN))
    success = rng.random() < p_success

    timeout_sec = min(max(900.0, 4.0 * duration * 60.0), 7200.0)
    if success:
        wall_time = max(20.0, rng.uniform(0.30, 0.85) * duration * 60.0)
    else:
        wall_time = timeout_sec

    factor_in = SIM_ARM_FACTOR_IN[arm]
    factor_out = SIM_ARM_FACTOR_OUT[arm]
    tokens_in = int((SIM_TOKENS_IN_BASE + SIM_TOKENS_IN_PER_MIN * duration) * factor_in * rng.uniform(0.85, 1.15))
    tokens_out = int((SIM_TOKENS_OUT_BASE + SIM_TOKENS_OUT_PER_MIN * duration) * factor_out * rng.uniform(0.85, 1.15))

    if arm == "wolfepack":
        review_events = rng.randint(1, 2) + (1 if duration >= 40 and rng.random() < 0.5 else 0)
        repair_events = 1 if ((not success and rng.random() < 0.6) or (success and rng.random() < 0.25)) else 0
        rotation_events = 1 if duration >= 80 and rng.random() < 0.5 else 0
    else:
        review_events = repair_events = rotation_events = 0
    interventions = review_events + repair_events + rotation_events

    rates = prices.get(plan["model"], {"input_per_mtok": 0.0, "output_per_mtok": 0.0, "cache_read_per_mtok": 0.0})
    return {
        "success": success,
        "wall_time_sec": wall_time,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "estimated_cost_usd": token_cost_usd(tokens_in, tokens_out, rates),
        "interventions": interventions,
        "review_events": review_events,
        "repair_events": repair_events,
        "rotation_events": rotation_events,
        "runner": "dry-run-simulated",
    }


def live_outcome(
    entry: dict[str, Any],
    plan: dict[str, Any],
    runner_command: str,
    timeout: int,
    prices: dict[str, dict[str, float]],
) -> dict[str, Any]:
    """Execute one task through an external runner adapter.

    Protocol: the adapter is spawned once per task; the task spec arrives as a
    JSON object on stdin and the adapter must print a JSON result on stdout.
    Required result keys: ``success`` (bool), ``wall_time_sec`` (number),
    ``tokens_in`` / ``tokens_out`` (ints). Optional: ``estimated_cost_usd``,
    ``interventions``, ``review_events``, ``repair_events``, ``rotation_events``.
    A failing/timeout/malformed adapter run degrades to a failed receipt with a
    ``runner_error`` note instead of aborting the cohort.
    """
    task = entry["task"]
    spec = {
        "task_id": task["task_id"],
        "arm": entry["arm"],
        "model": plan["model"],
        "human_duration_min": task["human_duration_min"],
        "category": task["category"],
        "difficulty_band": task["difficulty_band"],
        "grading": task["grading"],
        "seed": plan["seed"],
        "dry_run": False,
    }
    cmd = _split_command(runner_command)
    failure_base: dict[str, Any] = {
        "success": False,
        "wall_time_sec": 0.0,
        "tokens_in": 0,
        "tokens_out": 0,
        "estimated_cost_usd": 0.0,
        "interventions": 0,
        "review_events": 0,
        "repair_events": 0,
        "rotation_events": 0,
        "runner": "live-adapter",
    }
    try:
        proc = subprocess.run(  # noqa: S603 - command comes from an explicit CLI flag
            cmd,
            input=json.dumps(spec),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {**failure_base, "wall_time_sec": float(timeout), "runner_error": f"runner timed out after {timeout}s"}
    except OSError as exc:
        return {**failure_base, "runner_error": f"runner spawn failed: {exc}"}

    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()[:400]
        return {**failure_base, "runner_error": f"runner exited {proc.returncode}: {stderr}"}
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return {**failure_base, "runner_error": f"runner stdout is not valid JSON: {exc}"}
    if not isinstance(result, dict):
        return {**failure_base, "runner_error": "runner result JSON must be an object"}

    missing = [k for k in ("success", "wall_time_sec", "tokens_in", "tokens_out") if k not in result]
    if missing:
        return {**failure_base, "runner_error": f"runner result missing keys: {missing}"}
    if not isinstance(result["success"], bool):
        return {**failure_base, "runner_error": "runner result 'success' must be a boolean"}

    outcome = dict(failure_base)
    outcome["success"] = result["success"]
    try:
        outcome["wall_time_sec"] = float(result["wall_time_sec"])
        outcome["tokens_in"] = int(result["tokens_in"])
        outcome["tokens_out"] = int(result["tokens_out"])
    except (TypeError, ValueError):
        return {**failure_base, "runner_error": "runner result numeric fields must be numbers"}
    for key in ("interventions", "review_events", "repair_events", "rotation_events"):
        if key in result:
            try:
                outcome[key] = int(result[key])
            except (TypeError, ValueError):
                return {**failure_base, "runner_error": f"runner result '{key}' must be an int"}
    rates = prices.get(plan["model"], {"input_per_mtok": 0.0, "output_per_mtok": 0.0, "cache_read_per_mtok": 0.0})
    if isinstance(result.get("estimated_cost_usd"), (int, float)) and not isinstance(result.get("estimated_cost_usd"), bool):
        outcome["estimated_cost_usd"] = float(result["estimated_cost_usd"])
    else:
        outcome["estimated_cost_usd"] = token_cost_usd(outcome["tokens_in"], outcome["tokens_out"], rates)
    return outcome


# --------------------------------------------------------------------------
# Grading integrity & receipts
# --------------------------------------------------------------------------


def finalize_receipt(
    entry: dict[str, Any],
    outcome: dict[str, Any],
    plan: dict[str, Any],
    manifest_path: pathlib.Path | str,
) -> dict[str, Any]:
    """Assemble the per-task receipt and stamp ``grading_integrity``.

    Layer 1 (pin-time): the entry's ``integrity_preset`` is ``tampered`` when the
    live grading block no longer matches its pinned hash. Layer 2 (run-time):
    the manifest file's SHA-256 must still equal the plan-time snapshot.
    """
    task = entry["task"]
    integrity = "verified"
    if plan["skip_grading"]:
        integrity = "skipped"
    elif entry["integrity_preset"] == "tampered":
        integrity = "tampered"
    else:
        current = sha256_file(manifest_path)
        if current != plan["manifest_sha256"]:
            integrity = "tampered"

    receipt: dict[str, Any] = {
        "task_id": task["task_id"],
        "arm": entry["arm"],
        "model": plan["model"],
        "human_duration_min": task["human_duration_min"],
        "success": bool(outcome["success"]),
        "wall_time_sec": round(float(outcome["wall_time_sec"]), 1),
        "tokens_in": int(outcome["tokens_in"]),
        "tokens_out": int(outcome["tokens_out"]),
        "estimated_cost_usd": round(float(outcome["estimated_cost_usd"]), 6),
        "interventions": int(outcome.get("interventions", 0)),
        "review_events": int(outcome.get("review_events", 0)),
        "repair_events": int(outcome.get("repair_events", 0)),
        "rotation_events": int(outcome.get("rotation_events", 0)),
        "grading_integrity": integrity,
        "manifest_commit": plan["manifest_commit"],
        "category": task["category"],
        "difficulty_band": task["difficulty_band"],
        "dry_run": plan["dry_run"],
        "runner": outcome.get("runner", "live-adapter" if not plan["dry_run"] else "dry-run-simulated"),
    }
    if outcome.get("runner_error"):
        receipt["runner_error"] = outcome["runner_error"]
    return receipt


# --------------------------------------------------------------------------
# Logistic time-horizon estimator (stdlib MLE + seeded bootstrap)
# --------------------------------------------------------------------------


def _logistic_p(duration_min: float, t50: float, slope: float) -> float:
    z = (duration_min - t50) / slope
    z = max(-60.0, min(60.0, z))
    return 1.0 / (1.0 + math.exp(-z))


def _loglik(points: list[tuple[float, int]], t50: float, slope: float) -> float:
    ll = 0.0
    for duration, success in points:
        p = min(max(_logistic_p(duration, t50, slope), 1e-12), 1.0 - 1e-12)
        ll += math.log(p) if success else math.log(1.0 - p)
    return ll


def _mle_fit(
    points: list[tuple[float, int]],
    t_lo: float,
    t_hi: float,
    s_lo: float,
    s_hi: float,
    *,
    coarse: int = 31,
    refine_rounds: int = 14,
    refine_grid: int = 15,
) -> tuple[float, float, float]:
    """Grid-refinement MLE of (t50, slope) for the logistic success curve.

    Coarse linear (t50) x log (slope) grid, then iterative box refinement around
    the incumbent best. Deterministic; stdlib ``math`` only.
    """
    s_ratio = s_hi / s_lo
    t_vals = [t_lo + (t_hi - t_lo) * i / (coarse - 1) for i in range(coarse)]
    s_vals = [s_lo * s_ratio ** (j / (coarse - 1)) for j in range(coarse)]
    best_t, best_s, best_ll = t_vals[0], s_vals[0], -math.inf
    for t50 in t_vals:
        for slope in s_vals:
            ll = _loglik(points, t50, slope)
            if ll > best_ll:
                best_ll, best_t, best_s = ll, t50, slope

    dt = (t_hi - t_lo) / (coarse - 1)
    dls = math.log(s_ratio) / (coarse - 1)
    for _ in range(refine_rounds):
        dt *= 0.5
        dls *= 0.5
        lo_t, hi_t = best_t - 2 * dt, best_t + 2 * dt
        lo_s, hi_s = best_s * math.exp(-2 * dls), best_s * math.exp(2 * dls)
        rt = [lo_t + (hi_t - lo_t) * i / (refine_grid - 1) for i in range(refine_grid)]
        rs = [lo_s * (hi_s / lo_s) ** (j / (refine_grid - 1)) for j in range(refine_grid)]
        for t50 in rt:
            for slope in rs:
                if slope <= 0:
                    continue
                ll = _loglik(points, t50, slope)
                if ll > best_ll:
                    best_ll, best_t, best_s = ll, t50, slope
    return best_t, best_s, best_ll


def _percentile(sorted_vals: list[float], q: float) -> float | None:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = q * (len(sorted_vals) - 1)
    lo, hi = int(math.floor(idx)), int(math.ceil(idx))
    if lo == hi:
        return sorted_vals[lo]
    frac = idx - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def _fit_arm(arm: str, receipts: list[dict[str, Any]], *, bootstrap: int, seed: int) -> dict[str, Any]:
    """Fit one arm's time horizon from its verified receipts."""
    eligible = [r for r in receipts if r["grading_integrity"] == "verified"]
    n_excluded_tampered = sum(1 for r in receipts if r["grading_integrity"] == "tampered")
    n_grading_skipped = sum(1 for r in receipts if r["grading_integrity"] == "skipped")
    points = [(float(r["human_duration_min"]), int(bool(r["success"]))) for r in eligible]
    n = len(points)
    base: dict[str, Any] = {
        "arm": arm,
        "n_receipts": len(receipts),
        "n_tasks": n,
        "n_excluded_tampered": n_excluded_tampered,
        "n_grading_skipped": n_grading_skipped,
        "small_sample_warning": n < SMALL_SAMPLE_N,
        "leaderboard_safe": False,
        "official_metr_score": False,
    }
    if n < SMALL_SAMPLE_N:
        base["small_sample_note"] = SMALL_SAMPLE_NOTE
    base["points"] = sorted(points)

    if n == 0:
        base.update(
            {
                "fit_status": "no_verifiable_receipts",
                "n_success": 0,
                "pass_rate": None,
                "t50_min": None,
                "t80_min": None,
                "slope_s_min": None,
                "ci95": {"t50_min": None, "t80_min": None},
                "bootstrap_resamples": bootstrap,
                "bootstrap_valid_resamples": 0,
                "fit_note": "No receipts with grading_integrity=verified; fix integrity findings before reading any horizon.",
            }
        )
        return base

    k = sum(y for _, y in points)
    base["n_success"] = k
    base["pass_rate"] = round(k / n, 4)
    durations = [t for t, _ in points]
    t_min, t_max = min(durations), max(durations)

    if k == 0:
        base.update(
            {
                "fit_status": "degenerate_all_failure",
                "t50_min": None,
                "t80_min": None,
                "slope_s_min": None,
                "ci95": {"t50_min": None, "t80_min": None},
                "bootstrap_resamples": bootstrap,
                "bootstrap_valid_resamples": 0,
                "fit_note": "All tasks failed: the 50% horizon lies below the shortest calibrated task (right edge of the cohort).",
            }
        )
        return base
    if k == n:
        base.update(
            {
                "fit_status": "degenerate_all_success",
                "t50_min": None,
                "t80_min": None,
                "slope_s_min": None,
                "ci95": {"t50_min": None, "t80_min": None},
                "bootstrap_resamples": bootstrap,
                "bootstrap_valid_resamples": 0,
                "fit_note": "All tasks succeeded: the 50% horizon is right-censored above the longest calibrated task; extend the manifest with longer tasks.",
            }
        )
        return base

    t50, slope, _ll = _mle_fit(
        points,
        t_lo=0.0,
        t_hi=4.0 * t_max,
        s_lo=max(0.05, 0.05 * t_min),
        s_hi=8.0 * t_max,
    )
    t80 = t50 + slope * LN4

    rng = random.Random(f"bootstrap|{seed}|{arm}")
    boot_t50: list[float] = []
    boot_t80: list[float] = []
    valid = 0
    for _ in range(bootstrap):
        sample = [points[rng.randrange(n)] for _ in range(n)]
        ys = {y for _, y in sample}
        if len(ys) != 2:
            continue  # degenerate resample carries no horizon information
        valid += 1
        b_t50, b_slope, _ = _mle_fit(
            sample,
            t_lo=0.0,
            t_hi=4.0 * t_max,
            s_lo=max(0.05, 0.05 * t_min),
            s_hi=8.0 * t_max,
            coarse=21,
            refine_rounds=8,
            refine_grid=11,
        )
        boot_t50.append(b_t50)
        boot_t80.append(b_t50 + b_slope * LN4)

    def _ci(vals: list[float]) -> list[float] | None:
        if valid < 5:
            return None
        ordered = sorted(vals)
        lo = _percentile(ordered, 0.025)
        hi = _percentile(ordered, 0.975)
        return [round(lo, 2), round(hi, 2)] if lo is not None and hi is not None else None

    base.update(
        {
            "fit_status": "ok",
            "t50_min": round(t50, 2),
            "t80_min": round(t80, 2),
            "slope_s_min": round(slope, 2),
            "ci95": {"t50_min": _ci(boot_t50), "t80_min": _ci(boot_t80)},
            "bootstrap_resamples": bootstrap,
            "bootstrap_valid_resamples": valid,
            "fit_note": None,
        }
    )
    return base


def fit_time_horizon(
    receipts: list[dict[str, Any]],
    *,
    bootstrap: int = BOOTSTRAP_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Per-arm logistic 50%/80% time-horizon fits with bootstrap 95% CIs.

    Only receipts with ``grading_integrity == "verified"`` enter the fit;
    tampered and skipped receipts are counted and reported per arm. Every fit
    over ``n < 20`` tasks carries ``small_sample_warning: true`` and can never
    be represented as an official METR leaderboard score.
    """
    if bootstrap < 0:
        raise PilotError("--bootstrap must be >= 0")
    arms = sorted({str(r["arm"]) for r in receipts})
    horizons = {arm: _fit_arm(arm, [r for r in receipts if r["arm"] == arm], bootstrap=bootstrap, seed=seed) for arm in arms}
    return {
        "generated_utc": _utcnow(),
        "method": "logistic MLE (grid refinement) on success vs human-calibrated duration; t80 = t50 + slope*ln(4)",
        "small_sample_threshold": SMALL_SAMPLE_N,
        "official_metr_score": False,
        "leaderboard_safe": False,
        "horizons": horizons,
    }


# --------------------------------------------------------------------------
# Frontier cost quote (never executes a paid call)
# --------------------------------------------------------------------------


def quote_frontier_spend(
    receipts: list[dict[str, Any]],
    prices: dict[str, dict[str, float]],
    *,
    prices_path: pathlib.Path | str,
    observed_model: str,
) -> dict[str, Any]:
    """Estimate matched-cohort spend per priced model WITHOUT any paid call.

    Multiplies the token profiles already present in ``receipts`` by the price
    table. Cache-read discounts are ignored (conservative upper bound).
    """
    arms = sorted({str(r["arm"]) for r in receipts})
    estimates: list[dict[str, Any]] = []
    for model, rates in prices.items():
        for arm in arms:
            arm_receipts = [r for r in receipts if r["arm"] == arm]
            tokens_in = sum(int(r["tokens_in"]) for r in arm_receipts)
            tokens_out = sum(int(r["tokens_out"]) for r in arm_receipts)
            estimates.append(
                {
                    "model": model,
                    "arm": arm,
                    "n_tasks": len(arm_receipts),
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "estimated_cost_usd": round(token_cost_usd(tokens_in, tokens_out, rates), 4),
                }
            )
    totals: dict[str, Any] = {}
    for model in prices:
        by_arm = {e["arm"]: e["estimated_cost_usd"] for e in estimates if e["model"] == model}
        totals[model] = {"by_arm": by_arm, "matched_cohort_total_usd": round(sum(by_arm.values()), 4)}
    return {
        "generated_utc": _utcnow(),
        "paid_calls_executed": 0,
        "authorization_required": True,
        "authorization_note": (
            "Explicit CEO/<MANAGER_NAME> authorization is required before ANY live frontier spend. "
            "This quote never executes a paid call."
        ),
        "prices_source": str(prices_path),
        "prices_usd_per_mtok": prices,
        "observed_model": observed_model,
        "cohort": {
            "n_tasks": len({r["task_id"] for r in receipts}),
            "n_receipts": len(receipts),
            "arms": arms,
        },
        "estimates": estimates,
        "totals_by_model": totals,
        "warning": (
            "Token profiles come from the supplied receipts (dry-run simulations unless a live cohort "
            "produced them); treat as order-of-magnitude planning numbers, not billing. Input prices are "
            "uncached; real spend with prompt caching lands lower."
        ),
    }


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def _write_json(path: pathlib.Path, obj: Any) -> None:
    """Write JSON with LF newlines and no BOM (repo line-ending policy)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def run_pilot(
    *,
    manifest_path: pathlib.Path | str = DEFAULT_MANIFEST,
    prices_path: pathlib.Path | str = DEFAULT_PRICES,
    arms: tuple[str, ...] | list[str] = ARMS,
    model: str = DEFAULT_MODEL,
    dry_run: bool = True,
    seed: int = DEFAULT_SEED,
    output_dir: pathlib.Path | str | None = None,
    skip_grading: bool = False,
    quote_frontier: bool = False,
    bootstrap: int = BOOTSTRAP_RESAMPLES,
    runner_command: str | None = None,
    runner_timeout: int = DEFAULT_RUNNER_TIMEOUT,
) -> dict[str, Any]:
    """Plan, execute, grade, fit and (optionally) quote one pilot cohort.

    Returns ``{"plan", "receipts", "horizons", "quote", "summary", "warnings"}``.
    Raises :class:`PilotError` on config/manifest problems (CLI exit 1).
    """
    manifest_path = pathlib.Path(manifest_path)
    prices_path = pathlib.Path(prices_path)
    manifest = load_manifest(manifest_path)
    errors = validate_manifest(manifest)
    if errors:
        raise PilotError("manifest validation failed:\n  - " + "\n  - ".join(errors))
    prices = load_prices(prices_path)

    plan = plan_run(
        manifest,
        manifest_path=manifest_path,
        arms=tuple(arms),
        model=model,
        seed=seed,
        dry_run=dry_run,
        skip_grading=skip_grading,
        runner_command=runner_command,
        runner_timeout=runner_timeout,
    )

    receipts: list[dict[str, Any]] = []
    for entry in plan["entries"]:
        if dry_run:
            outcome = dry_run_outcome(entry, plan, prices)
        else:
            outcome = live_outcome(entry, plan, str(runner_command), runner_timeout, prices)
        receipts.append(finalize_receipt(entry, outcome, plan, manifest_path))

    horizons = fit_time_horizon(receipts, bootstrap=bootstrap, seed=seed)
    quote = (
        quote_frontier_spend(receipts, prices, prices_path=prices_path, observed_model=model)
        if quote_frontier
        else None
    )

    tampered = [r for r in receipts if r["grading_integrity"] == "tampered"]
    runner_errors = [r for r in receipts if r.get("runner_error")]
    warnings: list[str] = []
    for arm_fit in horizons["horizons"].values():
        if arm_fit.get("small_sample_warning"):
            warnings.append(f"[{arm_fit['arm']}] {SMALL_SAMPLE_NOTE}")
    if plan["pin_status"] == "pending":
        warnings.append(
            f"pin status: pending ({plan['placeholder_pin_field_count']} PLACEHOLDER- fields) — "
            "resolve the pinning protocol before reporting any horizon as METR-aligned"
        )
    if tampered:
        warnings.append(f"grading integrity: {len(tampered)} tampered receipt(s) — CLI exits 2")
    if runner_errors:
        warnings.append(f"{len(runner_errors)} receipt(s) carry runner_error notes")

    summary = {
        "run_id": plan["run_id"],
        "created_utc": plan["created_utc"],
        "model": model,
        "dry_run": dry_run,
        "seed": seed,
        "arms": plan["arms"],
        "pin_status": plan["pin_status"],
        "n_tasks": len(manifest["tasks"]),
        "n_receipts": len(receipts),
        "pass_rate_by_arm": {name: fit.get("pass_rate") for name, fit in horizons["horizons"].items()},
        "integrity_counts": {
            "verified": sum(1 for r in receipts if r["grading_integrity"] == "verified"),
            "tampered": len(tampered),
            "skipped": sum(1 for r in receipts if r["grading_integrity"] == "skipped"),
        },
        "total_estimated_cost_usd": round(sum(float(r["estimated_cost_usd"]) for r in receipts), 6),
        "n_runner_errors": len(runner_errors),
        "exit_code": EXIT_INTEGRITY if tampered else EXIT_OK,
    }

    result: dict[str, Any] = {
        "plan": plan,
        "receipts": receipts,
        "horizons": horizons,
        "quote": quote,
        "summary": summary,
        "warnings": warnings,
    }
    if output_dir is not None:
        out = pathlib.Path(output_dir)
        _write_json(out / "run_manifest.json", plan)
        _write_json(out / "receipts.json", receipts)
        _write_json(out / "horizon_fit.json", horizons)
        if quote is not None:
            _write_json(out / "frontier_cost_quote.json", quote)
        _write_json(out / "summary.json", summary)
        result["artifacts_dir"] = str(out)
    return result


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


class _PilotArgumentParser(argparse.ArgumentParser):
    """argparse that raises :class:`PilotError` so usage errors exit 1
    (argparse's default exit code 2 is reserved for integrity failures)."""

    def error(self, message: str) -> Any:  # noqa: D102
        raise PilotError(message)


def build_parser() -> _PilotArgumentParser:
    parser = _PilotArgumentParser(
        prog="pilot.py",
        description="METR-style time-horizon pilot for WolfePack (Bead wp-ua5): benign SE tasks only, zero spend by default.",
    )
    parser.add_argument("--arm", choices=("vanilla", "wolfepack", "both"), default="both",
                        help="matched arm(s) to run (default: both)")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help=f"model alias for the cohort (default: {DEFAULT_MODEL}; $0 local)")
    parser.add_argument("--dry-run", action="store_true",
                        help="explicit safe dry-run (also the default mode; zero spend, zero network)")
    parser.add_argument("--live", action="store_true",
                        help="execute through --runner-command instead of the dry-run simulator")
    parser.add_argument("--runner-command", default=None,
                        help='live adapter command; task spec JSON on stdin, result JSON on stdout')
    parser.add_argument("--runner-timeout", type=int, default=DEFAULT_RUNNER_TIMEOUT,
                        help=f"per-task live runner timeout in seconds (default: {DEFAULT_RUNNER_TIMEOUT})")
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST), help="path to tasks_manifest.json")
    parser.add_argument("--prices", default=str(DEFAULT_PRICES), help="path to frontier_prices.yaml")
    parser.add_argument("--output-dir", default=None, help="directory for run artifacts (run_manifest/receipts/horizon_fit/summary[/quote])")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help=f"dry-run determinism seed (default: {DEFAULT_SEED})")
    parser.add_argument("--skip-grading", action="store_true",
                        help="stamp receipts grading_integrity=skipped instead of verifying hashes")
    parser.add_argument("--quote-frontier", action="store_true",
                        help="also emit the matched-cohort frontier cost quote (never executes a paid call)")
    parser.add_argument("--bootstrap", type=int, default=BOOTSTRAP_RESAMPLES,
                        help=f"bootstrap resamples for the 95%% CI (default: {BOOTSTRAP_RESAMPLES})")
    parser.add_argument("--rehash", action="store_true",
                        help="re-pin every grading_sha256 in the manifest from its live grading block, then exit")
    parser.add_argument("--json", action="store_true", help="print the full machine-readable result instead of the human report")
    return parser


def format_report(result: dict[str, Any]) -> str:
    plan = result["plan"]
    summary = result["summary"]
    lines = [
        "METR time-horizon pilot (wp-ua5)",
        f"  mode: {'dry-run' if plan['dry_run'] else 'live'} | model: {plan['model']} | "
        f"arms: {', '.join(plan['arms'])} | seed: {plan['seed']}",
        f"  manifest: {plan['manifest_path']} (pin status: {plan['pin_status']}"
        + (f", {plan['placeholder_pin_field_count']} PLACEHOLDER- fields" if plan["pin_status"] == "pending" else "")
        + f") | manifest_commit: {plan['manifest_commit']}",
        f"  receipts: {summary['n_receipts']} ({summary['n_tasks']} tasks x {len(plan['arms'])} arms) | "
        f"integrity: {summary['integrity_counts']['verified']} verified, "
        f"{summary['integrity_counts']['tampered']} tampered, {summary['integrity_counts']['skipped']} skipped | "
        f"estimated spend: ${summary['total_estimated_cost_usd']:.6f}",
    ]
    for name, fit in result["horizons"]["horizons"].items():
        ci = fit.get("ci95") or {}

        def _fmt_ci(key: str) -> str:
            bounds = ci.get(key)
            return f" [CI {bounds[0]} to {bounds[1]}]" if bounds else " [CI n/a]"

        if fit["fit_status"] == "ok":
            lines.append(
                f"  [{name}] pass {fit['n_success']}/{fit['n_tasks']} ({fit['pass_rate'] * 100:.1f}%) | "
                f"t50 ~ {fit['t50_min']} min{_fmt_ci('t50_min')} | t80 ~ {fit['t80_min']} min{_fmt_ci('t80_min')}"
            )
        else:
            lines.append(f"  [{name}] {fit['fit_status']}: {fit.get('fit_note')}")
        if fit.get("small_sample_warning"):
            lines.append(f"  [{name}] SMALL-SAMPLE WARNING: {fit.get('small_sample_note', SMALL_SAMPLE_NOTE)}")
    quote = result.get("quote")
    if quote is not None:
        lines.append(f"  frontier quote (paid calls executed: {quote['paid_calls_executed']} — {quote['authorization_note'].split('.')[0]}):")
        for model_name in quote["prices_usd_per_mtok"]:
            totals = quote["totals_by_model"].get(model_name, {})
            by_arm = totals.get("by_arm", {})
            arm_parts = " + ".join(f"{arm} ${cost:.4f}" for arm, cost in by_arm.items())
            lines.append(f"    {model_name}: {arm_parts} = ${totals.get('matched_cohort_total_usd', 0.0):.4f} matched cohort")
    for warning in result["warnings"]:
        lines.append(f"  WARNING: {warning}")
    if result.get("artifacts_dir"):
        lines.append(f"  artifacts: {result['artifacts_dir']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.live and args.dry_run:
            raise PilotError("--live and --dry-run are mutually exclusive (dry-run is the default safe mode)")
        if args.rehash:
            count = rehash_manifest(args.manifest)
            print(f"re-pinned {count} grading_sha256 values in {args.manifest}")
            return EXIT_OK
        dry_run = not args.live
        arms = ARMS if args.arm == "both" else (args.arm,)
        result = run_pilot(
            manifest_path=args.manifest,
            prices_path=args.prices,
            arms=arms,
            model=args.model,
            dry_run=dry_run,
            seed=args.seed,
            output_dir=args.output_dir,
            skip_grading=args.skip_grading,
            quote_frontier=args.quote_frontier,
            bootstrap=args.bootstrap,
            runner_command=args.runner_command,
            runner_timeout=args.runner_timeout,
        )
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            print(format_report(result))
        return int(result["summary"]["exit_code"])
    except PilotError as exc:
        print(f"pilot: error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except KeyboardInterrupt:
        print("pilot: interrupted", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())