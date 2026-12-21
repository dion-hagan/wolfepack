"""Fleet scaling, Basalt KV-thrash telemetry & run-concurrency analytics (wp-dcu.2).

Provides:
1. Non-blocking Basalt telemetry polling (``/v1/status``, ``/metrics``, ``/slots``)
   with strict ``<= 1.5s`` HTTP timeout and graceful offline degradation
   (``basalt_online: false``) so ``/api/usage`` and ``/api/usage/scaling`` never stall.
2. Bounded JSONL ring-buffer persistence (default max 2,000 samples) with
   atomic rotation and ``24h`` / ``7d`` / ``30d`` / ``all`` window filtering.
3. Fast ``*.meta.json``-only historical run-concurrency correlation bucketing
   (never opens ``.events.jsonl`` transcripts) across **Basalt Slots**
   (``1, 2, 3, 4, 5, 6+``) and **Total Fleet Agents**
   (``1..2, 3..4, 5..6, 7..8, 9..10, 11..14, 15..20, 20+``) with computed
   failure/throughput degradation ``knee_annotation`` markers.
4. Optional low-overhead background sampler thread (``ScalingTelemetryPoller``).

All emitted timestamps are strictly ISO-8601 UTC ending in ``Z``.
"""
from __future__ import annotations

import copy
import datetime
import json
import math
import os
import pathlib
import re
import statistics
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable

# ---------------------------------------------------------------------------
# Constants & module-level paths (sandboxed in tests/_isolation.py)
# ---------------------------------------------------------------------------

DEFAULT_BASALT_URL = "http://127.0.0.1:8085"
DEFAULT_TELEMETRY_PATH = pathlib.Path.home() / ".wolfepack" / "scaling-telemetry.jsonl"
DEFAULT_MAX_SAMPLES = 2000
DEFAULT_TIMELINE_LIMIT = 180
MAX_TIMELINE_LIMIT = 300
MAX_POLL_TIMEOUT_S = 1.5
DEFAULT_POLL_TIMEOUT_S = 0.6
DEFAULT_POLL_INTERVAL_S = 30.0
DEFAULT_REQUEST_CACHE_TTL_S = 10.0

# Disabled by tests/_isolation.py so hermetic tests never probe a live :8085
# server unless they explicitly inject ``http_get`` or override this flag.
_LIVE_BASALT_POLL_ENABLED = True

_TELEMETRY_LOCK = threading.RLock()
_POLL_CACHE_LOCK = threading.Lock()
_POLL_CACHE: dict[str, Any] = {"ts": 0.0, "sample": None}
_BUCKETS_CACHE_LOCK = threading.Lock()
_BUCKETS_CACHE: dict[tuple[str, Any, int], dict[str, Any]] = {}
_BUCKETS_CACHE_MAX_ENTRIES = 16
_BUCKETS_NOW_QUANTUM_S = 30
_STALE_RUNNING_MAX_AGE_S = 3600.0

_VALID_WINDOWS = ("24h", "7d", "30d", "all")
_WINDOW_DELTAS: dict[str, datetime.timedelta | None] = {
    "24h": datetime.timedelta(hours=24),
    "7d": datetime.timedelta(days=7),
    "30d": datetime.timedelta(days=30),
    "all": None,
}

# Bucket specifications: (label, min_inclusive, max_inclusive_or_None)
BASALT_BUCKET_SPECS: tuple[tuple[str, int, int | None], ...] = (
    ("1", 1, 1),
    ("2", 2, 2),
    ("3", 3, 3),
    ("4", 4, 4),
    ("5", 5, 5),
    ("6+", 6, None),
)

FLEET_BUCKET_SPECS: tuple[tuple[str, int, int | None], ...] = (
    ("1..2", 1, 2),
    ("3..4", 3, 4),
    ("5..6", 5, 6),
    ("7..8", 7, 8),
    ("9..10", 9, 10),
    ("11..14", 11, 14),
    ("15..20", 15, 20),
    ("20+", 21, None),
)

# Knee detection thresholds
FAILURE_REDLINE_PCT = 25.0
TOK_S_DROP_RATIO = 0.70  # >= 30% drop relative to low-concurrency baseline

# Prometheus line regex: metric_name{optional_labels} value [optional_ts]
_PROM_LINE_RE = re.compile(
    r"^([A-Za-z_:][A-Za-z0-9_:]*)(?:\{[^}]*\})?\s+([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|NaN|\+Inf|-Inf)"
)

_BASALT_MODEL_MARKERS = ("local-basalt", "basalt/", "basalt:", "nvfp4")
_DONE_STATUSES = frozenset({"done", "completed", "success", "succeeded"})
_FAILED_STATUSES = frozenset({"failed", "error", "errored", "crashed", "timeout", "timed_out"})
_STOPPED_STATUSES = frozenset({"stopped", "killed", "cancelled", "canceled", "aborted", "interrupted"})
_PARTIAL_STATUSES = frozenset({"partial"})
_BLOCKED_STATUSES = frozenset({"blocked", "needs_input", "waiting_approval"})


# ---------------------------------------------------------------------------
# Helpers: time, numbers, paths, URLs
# ---------------------------------------------------------------------------

def _utc_now(now: datetime.datetime | None = None) -> datetime.datetime:
    if now is None:
        return datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=datetime.timezone.utc)
    return now.astimezone(datetime.timezone.utc)


def format_iso_utc(dt: datetime.datetime | None = None) -> str:
    """Format a datetime as canonical ISO-8601 UTC ending in ``Z``."""
    return _utc_now(dt).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_utc(raw: Any) -> datetime.datetime | None:
    """Parse an ISO-8601 timestamp or Unix epoch number into a UTC datetime."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        if not math.isfinite(raw) or raw <= 0:
            return None
        # Handle millisecond epoch timestamps gracefully.
        ts = float(raw) / 1000.0 if raw > 1e12 else float(raw)
        try:
            return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def normalize_window(window: str | None) -> str:
    w = str(window or "7d").strip().lower()
    return w if w in _VALID_WINDOWS else "7d"


def default_telemetry_path() -> pathlib.Path:
    env_override = os.environ.get("WOLFEPACK_SCALING_TELEMETRY_FILE", "").strip()
    if env_override:
        return pathlib.Path(env_override).expanduser()
    return DEFAULT_TELEMETRY_PATH


def get_basalt_base_url(override: str | None = None) -> str:
    """Return the normalized Basalt base URL (no trailing slash or ``/v1``)."""
    raw = (
        override
        or os.environ.get("WOLFEPACK_BASALT_URL")
        or os.environ.get("BASALT_URL")
        or DEFAULT_BASALT_URL
    )
    base = str(raw or DEFAULT_BASALT_URL).strip().rstrip("/")
    if base.lower().endswith("/v1"):
        base = base[:-3].rstrip("/")
    return base or DEFAULT_BASALT_URL


def is_scaling_poll_disabled_by_env() -> bool:
    val = str(os.environ.get("WOLFEDEN_DISABLE_SCALING_POLL", "")).strip().lower()
    return val in ("1", "true", "yes", "on")


def _opt_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _opt_int(val: Any) -> int | None:
    f = _opt_float(val)
    if f is None:
        return None
    return int(round(f))


def _pct_from_rate(val: Any) -> float | None:
    """Convert a 0..1 fraction or 0..100 percentage into a clamped 0..100 float."""
    f = _opt_float(val)
    if f is None or f < 0:
        return None
    pct = f * 100.0 if f <= 1.0 else f
    return round(min(100.0, max(0.0, pct)), 2)


def _first_num(mapping: Any, *keys: str) -> float | None:
    if not isinstance(mapping, dict):
        return None
    for k in keys:
        if k in mapping:
            f = _opt_float(mapping.get(k))
            if f is not None:
                return f
    return None


def _round_opt(val: float | None, digits: int = 2) -> float | None:
    if val is None or not math.isfinite(val):
        return None
    return round(val, digits)


def reset_scaling_telemetry_state() -> None:
    """Reset in-memory poll and bucket caches (called by tests/_isolation.py)."""
    with _POLL_CACHE_LOCK:
        _POLL_CACHE["ts"] = 0.0
        _POLL_CACHE["sample"] = None
    with _BUCKETS_CACHE_LOCK:
        _BUCKETS_CACHE.clear()


# ---------------------------------------------------------------------------
# Basalt /v1/status, /metrics, /slots parsers & poller
# ---------------------------------------------------------------------------

def parse_prometheus_metrics(text: str) -> dict[str, float]:
    """Parse Prometheus text exposition format into summed metric_name -> float."""
    out: dict[str, float] = {}
    if not text:
        return out
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROM_LINE_RE.match(line)
        if not m:
            continue
        name = m.group(1)
        val_str = m.group(2)
        try:
            val = float(val_str)
        except ValueError:
            continue
        if not math.isfinite(val):
            continue
        out[name] = out.get(name, 0.0) + val
    return out


def _extract_gpu_vram_mib(gpu_obj: Any) -> tuple[float | None, float | None]:
    """Extract (vram_used_mib, vram_total_mib) from Basalt machine.gpu dict or list."""
    if isinstance(gpu_obj, list):
        used_sum = 0.0
        total_sum = 0.0
        has_used = False
        has_total = False
        for item in gpu_obj:
            u, t = _extract_gpu_vram_mib(item)
            if u is not None:
                used_sum += u
                has_used = True
            if t is not None:
                total_sum += t
                has_total = True
        return (round(used_sum, 1) if has_used else None, round(total_sum, 1) if has_total else None)

    if not isinstance(gpu_obj, dict):
        return None, None

    used = _first_num(gpu_obj, "vram_used_mib", "used_mib", "memory_used_mib", "vram_used_mb", "used_mb")
    if used is None:
        gb = _first_num(gpu_obj, "vram_used_gib", "used_gib", "vram_used_gb", "used_gb")
        if gb is not None:
            used = gb * 1024.0
        else:
            b = _first_num(gpu_obj, "vram_used_bytes", "memory_used_bytes", "used_bytes")
            if b is not None:
                used = b / (1024.0 * 1024.0)

    total = _first_num(gpu_obj, "vram_total_mib", "total_mib", "memory_total_mib", "vram_total_mb", "total_mb")
    if total is None:
        gb = _first_num(gpu_obj, "vram_total_gib", "total_gib", "vram_total_gb", "total_gb")
        if gb is not None:
            total = gb * 1024.0
        else:
            b = _first_num(gpu_obj, "vram_total_bytes", "memory_total_bytes", "total_bytes")
            if b is not None:
                total = b / (1024.0 * 1024.0)

    return _round_opt(used, 1), _round_opt(total, 1)


def _extract_ram_gib(ram_obj: Any) -> tuple[float | None, float | None]:
    """Extract (ram_used_gib, ram_total_gib) from Basalt machine.ram dict."""
    if not isinstance(ram_obj, dict):
        return None, None

    used = _first_num(ram_obj, "used_gib", "ram_used_gib", "used_gb", "ram_used_gb")
    if used is None:
        mib = _first_num(ram_obj, "used_mib", "ram_used_mib", "used_mb")
        if mib is not None:
            used = mib / 1024.0
        else:
            b = _first_num(ram_obj, "used_bytes", "ram_used_bytes")
            if b is not None:
                used = b / (1024.0 ** 3)

    total = _first_num(ram_obj, "total_gib", "ram_total_gib", "total_gb", "ram_total_gb")
    if total is None:
        mib = _first_num(ram_obj, "total_mib", "ram_total_mib", "total_mb")
        if mib is not None:
            total = mib / 1024.0
        else:
            b = _first_num(ram_obj, "total_bytes", "ram_total_bytes")
            if b is not None:
                total = b / (1024.0 ** 3)

    return _round_opt(used, 2), _round_opt(total, 2)


def parse_basalt_payloads(
    *,
    status_json: dict[str, Any] | None = None,
    metrics_text: str | None = None,
    slots_json: Any = None,
) -> dict[str, Any]:
    """Extract normalized Basalt KV/throughput/hardware fields from raw responses."""
    status = status_json if isinstance(status_json, dict) else {}
    prom = parse_prometheus_metrics(metrics_text or "")
    slots_list: list[dict[str, Any]] = []
    if isinstance(slots_json, list):
        slots_list = [s for s in slots_json if isinstance(s, dict)]
    elif isinstance(slots_json, dict):
        raw_slots = slots_json.get("slots")
        if isinstance(raw_slots, list):
            slots_list = [s for s in raw_slots if isinstance(s, dict)]

    # --- KV hit rate (%) ----------------------------------------------------
    kv_hit_rate_pct: float | None = None
    requests_list = status.get("requests")
    req_hit_rates: list[float] = []
    req_tok_s: list[float] = []
    req_queued_or_preempted = 0
    if isinstance(requests_list, list):
        for req in requests_list:
            if not isinstance(req, dict):
                continue
            hr = _pct_from_rate(
                req.get("hit_rate")
                if req.get("hit_rate") is not None
                else req.get("kv_hit_rate", req.get("prompt_cache_hit_rate"))
            )
            if hr is not None:
                req_hit_rates.append(hr)
            ts_val = _first_num(req, "decode_tok_s", "tok_per_sec", "tokens_per_second", "gen_tok_s")
            if ts_val is not None and ts_val > 0:
                req_tok_s.append(ts_val)
            st_str = str(req.get("state") or req.get("status") or "").strip().lower()
            if st_str in ("queued", "waiting", "preempted", "deferred"):
                req_queued_or_preempted += 1

    if req_hit_rates:
        kv_hit_rate_pct = round(sum(req_hit_rates) / len(req_hit_rates), 2)

    live = status.get("live") if isinstance(status.get("live"), dict) else {}
    live_kv = live.get("kv") if isinstance(live.get("kv"), dict) else {}
    conv = status.get("conversation") if isinstance(status.get("conversation"), dict) else {}
    gaps = status.get("gaps") if isinstance(status.get("gaps"), dict) else {}
    gaps_counts = gaps.get("counts") if isinstance(gaps.get("counts"), dict) else {}

    if kv_hit_rate_pct is None:
        for cand in (
            live_kv.get("hit_rate_pct"),
            live_kv.get("hit_rate"),
            live_kv.get("cache_hit_rate"),
            live.get("kv_hit_rate_pct"),
            live.get("kv_hit_rate"),
            conv.get("hit_rate_pct"),
            conv.get("hit_rate"),
            status.get("kv_hit_rate_pct"),
            status.get("kv_hit_rate"),
        ):
            pct = _pct_from_rate(cand)
            if pct is not None:
                kv_hit_rate_pct = pct
                break

    if kv_hit_rate_pct is None and slots_list:
        slot_hrs = []
        for sl in slots_list:
            pct = _pct_from_rate(sl.get("hit_rate") if sl.get("hit_rate") is not None else sl.get("kv_hit_rate"))
            if pct is not None:
                slot_hrs.append(pct)
        if slot_hrs:
            kv_hit_rate_pct = round(sum(slot_hrs) / len(slot_hrs), 2)

    if kv_hit_rate_pct is None:
        for key in (
            "basalt_kv_hit_rate_pct",
            "basalt_kv_hit_rate",
            "basalt_kv_cache_hit_rate",
            "basalt_prefix_cache_hit_rate",
            "kv_cache_hit_rate",
        ):
            if key in prom:
                kv_hit_rate_pct = _pct_from_rate(prom[key])
                if kv_hit_rate_pct is not None:
                    break
        if kv_hit_rate_pct is None:
            hits = prom.get("basalt_kv_cache_hits_total")
            misses = prom.get("basalt_kv_cache_misses_total")
            if hits is not None and misses is not None and (hits + misses) > 0:
                kv_hit_rate_pct = round((hits / (hits + misses)) * 100.0, 2)

    # --- Cumulative eviction & CPU offload counters -------------------------
    evictions_total: int | None = None
    for cand in (
        conv.get("evictions"),
        live_kv.get("evictions"),
        gaps_counts.get("evictions"),
        status.get("evictions"),
    ):
        v = _opt_int(cand)
        if v is not None and v >= 0:
            evictions_total = v
            break
    if evictions_total is None:
        for key in (
            "basalt_conversation_evictions_total",
            "basalt_kv_evictions_total",
            "basalt_cache_evictions_total",
            "kv_evictions_total",
            "evictions_total",
        ):
            if key in prom:
                v = _opt_int(prom[key])
                if v is not None and v >= 0:
                    evictions_total = v
                    break

    cpu_offload_total: int | None = None
    for cand in (
        gaps_counts.get("cpu_offload"),
        live_kv.get("cpu_offload"),
        status.get("cpu_offload"),
    ):
        v = _opt_int(cand)
        if v is not None and v >= 0:
            cpu_offload_total = v
            break
    if cpu_offload_total is None:
        for key in (
            "basalt_gaps_cpu_offload_total",
            "basalt_cpu_offload_total",
            "basalt_kv_cpu_offload_total",
            "cpu_offload_total",
        ):
            if key in prom:
                v = _opt_int(prom[key])
                if v is not None and v >= 0:
                    cpu_offload_total = v
                    break

    # --- Queued or preempted count -----------------------------------------
    queued_val = _first_num(live, "queued", "waiting", "requests_queued")
    preempted_val = _first_num(live, "preempted", "preemptions")
    if queued_val is None:
        queued_val = _first_num(gaps_counts, "queued", "waiting")
    if preempted_val is None:
        preempted_val = _first_num(gaps_counts, "preempted", "preemptions")
    if preempted_val is None:
        preempted_val = _first_num(conv, "preemptions", "preempted")

    slot_queued = 0
    slot_busy = 0
    slot_tok_s: list[float] = []
    for sl in slots_list:
        state_s = str(sl.get("state") or sl.get("status") or "").strip().lower()
        if sl.get("is_processing") or state_s in ("processing", "running", "active", "busy"):
            slot_busy += 1
        if sl.get("queued") or sl.get("preempted") or state_s in ("queued", "waiting", "preempted", "deferred"):
            slot_queued += 1
        timings = sl.get("timings") if isinstance(sl.get("timings"), dict) else {}
        t_val = _first_num(sl, "decode_tok_s", "tok_per_sec", "tokens_per_second")
        if t_val is None:
            t_val = _first_num(timings, "predicted_per_second", "decode_tok_s", "tok_per_sec")
        if t_val is not None and t_val > 0:
            slot_tok_s.append(t_val)

    queued_or_preempted = 0
    if queued_val is not None or preempted_val is not None:
        queued_or_preempted = max(0, int(round((queued_val or 0.0) + (preempted_val or 0.0))))
    elif req_queued_or_preempted or slot_queued:
        queued_or_preempted = max(req_queued_or_preempted, slot_queued)
    else:
        prom_q = 0.0
        for key in (
            "basalt_requests_queued",
            "basalt_requests_waiting",
            "basalt_requests_preempted",
            "llamacpp:requests_deferred",
            "vllm:num_requests_waiting",
        ):
            if key in prom:
                prom_q += max(0.0, prom[key])
        queued_or_preempted = int(round(prom_q))

    # --- Decode tok/s -------------------------------------------------------
    decode_tok_s: float | None = None
    if req_tok_s:
        decode_tok_s = round(float(statistics.median(req_tok_s)), 2)
    if decode_tok_s is None:
        for cand in (
            _first_num(live, "decode_tok_s", "tok_per_sec", "throughput_tok_s", "tokens_per_second"),
            _first_num(live_kv, "decode_tok_s", "tok_per_sec"),
            _first_num(status, "decode_tok_s", "tok_per_sec", "tokens_per_second"),
        ):
            if cand is not None and cand >= 0:
                decode_tok_s = round(cand, 2)
                break
    if decode_tok_s is None and slot_tok_s:
        decode_tok_s = round(float(statistics.median(slot_tok_s)), 2)
    if decode_tok_s is None:
        for key in (
            "basalt_decode_tok_s",
            "basalt_decode_tokens_per_second",
            "basalt_predicted_tokens_seconds",
            "llamacpp:predicted_tokens_seconds",
            "generation_tokens_per_second",
        ):
            if key in prom and prom[key] >= 0:
                decode_tok_s = round(prom[key], 2)
                break

    # --- Hardware VRAM & RAM ------------------------------------------------
    machine = status.get("machine") if isinstance(status.get("machine"), dict) else {}
    vram_used_mib, vram_total_mib = _extract_gpu_vram_mib(machine.get("gpu"))
    ram_used_gib, ram_total_gib = _extract_ram_gib(machine.get("ram"))

    if vram_used_mib is None:
        if "basalt_gpu_vram_used_mib" in prom:
            vram_used_mib = round(prom["basalt_gpu_vram_used_mib"], 1)
        elif "basalt_gpu_vram_used_bytes" in prom:
            vram_used_mib = round(prom["basalt_gpu_vram_used_bytes"] / (1024.0 * 1024.0), 1)
    if vram_total_mib is None:
        if "basalt_gpu_vram_total_mib" in prom:
            vram_total_mib = round(prom["basalt_gpu_vram_total_mib"], 1)
        elif "basalt_gpu_vram_total_bytes" in prom:
            vram_total_mib = round(prom["basalt_gpu_vram_total_bytes"] / (1024.0 * 1024.0), 1)

    if ram_used_gib is None:
        if "basalt_ram_used_gib" in prom:
            ram_used_gib = round(prom["basalt_ram_used_gib"], 2)
        elif "basalt_ram_used_bytes" in prom:
            ram_used_gib = round(prom["basalt_ram_used_bytes"] / (1024.0 ** 3), 2)
    if ram_total_gib is None:
        if "basalt_ram_total_gib" in prom:
            ram_total_gib = round(prom["basalt_ram_total_gib"], 2)
        elif "basalt_ram_total_bytes" in prom:
            ram_total_gib = round(prom["basalt_ram_total_bytes"] / (1024.0 ** 3), 2)

    return {
        "kv_hit_rate_pct": kv_hit_rate_pct,
        "evictions_total": evictions_total,
        "cpu_offload_total": cpu_offload_total,
        "queued_or_preempted": queued_or_preempted,
        "decode_tok_s": decode_tok_s,
        "vram_used_mib": vram_used_mib,
        "vram_total_mib": vram_total_mib,
        "ram_used_gib": ram_used_gib,
        "ram_total_gib": ram_total_gib,
        "basalt_busy_slots": slot_busy if slots_list else None,
    }


def _default_http_get(url: str, timeout_s: float) -> tuple[int, str]:
    """Perform a short-timeout HTTP GET and return ``(status_code, text)``."""
    req = urllib.request.Request(url, headers={"Accept": "application/json, text/plain;q=0.9"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            body = resp.read(512 * 1024).decode("utf-8", errors="replace")
            return status_code, body
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(64 * 1024).decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return int(exc.code or 500), body


def poll_basalt_endpoints(
    *,
    basalt_url: str | None = None,
    timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    http_get: Callable[[str, float], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Poll Basalt ``/v1/status``, ``/metrics``, and ``/slots`` within a strict ``<= 1.5s`` budget.

    Never raises on connection refused, timeouts, or malformed responses.
    """
    base = get_basalt_base_url(basalt_url)
    # Clamp total budget strictly <= MAX_POLL_TIMEOUT_S (1.5s).
    per_req_budget = min(MAX_POLL_TIMEOUT_S, max(0.05, float(timeout_s)))
    deadline = time.monotonic() + MAX_POLL_TIMEOUT_S

    if http_get is None and not _LIVE_BASALT_POLL_ENABLED:
        return {
            "basalt_online": False,
            "basalt_url": base,
            "basalt_error": "live basalt poll disabled in test sandbox",
            "metrics": parse_basalt_payloads(),
        }

    getter = http_get or _default_http_get
    status_json: dict[str, Any] | None = None
    metrics_text: str | None = None
    slots_json: Any = None
    any_online = False
    last_err: str | None = None

    def _remaining() -> float:
        rem = deadline - time.monotonic()
        return min(per_req_budget, max(0.05, rem)) if rem > 0.02 else 0.0

    # 1) /v1/status — fast reachability gate; connection errors short-circuit immediately.
    rem = _remaining()
    if rem > 0:
        try:
            code, body = getter(f"{base}/v1/status", rem)
            if 200 <= code < 300:
                any_online = True
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, dict):
                        status_json = parsed
                except ValueError:
                    pass
            elif code < 500:
                # Server answered HTTP 4xx (e.g. older Basalt without /v1/status); try others.
                any_online = True
            else:
                last_err = f"/v1/status HTTP {code}"
        except Exception as exc:
            # Connection refused / timeout -> Basalt is offline; fail fast!
            return {
                "basalt_online": False,
                "basalt_url": base,
                "basalt_error": str(exc) or exc.__class__.__name__,
                "metrics": parse_basalt_payloads(),
            }

    # 2) /metrics (Prometheus text)
    rem = _remaining()
    if rem > 0:
        try:
            code, body = getter(f"{base}/metrics", rem)
            if 200 <= code < 300:
                any_online = True
                metrics_text = body
            elif not any_online:
                last_err = f"/metrics HTTP {code}"
        except Exception as exc:
            if not any_online:
                return {
                    "basalt_online": False,
                    "basalt_url": base,
                    "basalt_error": str(exc) or exc.__class__.__name__,
                    "metrics": parse_basalt_payloads(),
                }

    # 3) /slots (JSON)
    rem = _remaining()
    if rem > 0:
        try:
            code, body = getter(f"{base}/slots", rem)
            if 200 <= code < 300:
                any_online = True
                try:
                    slots_json = json.loads(body)
                except ValueError:
                    pass
            elif not any_online:
                last_err = f"/slots HTTP {code}"
        except Exception as exc:
            if not any_online:
                return {
                    "basalt_online": False,
                    "basalt_url": base,
                    "basalt_error": str(exc) or exc.__class__.__name__,
                    "metrics": parse_basalt_payloads(),
                }

    return {
        "basalt_online": any_online,
        "basalt_url": base,
        "basalt_error": None if any_online else (last_err or "basalt unreachable"),
        "metrics": parse_basalt_payloads(
            status_json=status_json,
            metrics_text=metrics_text,
            slots_json=slots_json,
        ),
    }


# ---------------------------------------------------------------------------
# Active agent split helper
# ---------------------------------------------------------------------------

def is_basalt_record(rec: dict[str, Any]) -> bool:
    """True when a session dict or meta.json represents a local-Basalt run."""
    if not isinstance(rec, dict):
        return False
    pid = str(rec.get("provider_id") or "").strip().lower()
    if pid == "local-basalt":
        return True
    blob = " ".join(
        str(rec.get(k) or "")
        for k in ("model", "resolved_model", "actual_model", "model_alias", "model_label")
    ).lower()
    return any(marker in blob for marker in _BASALT_MODEL_MARKERS)


def count_active_agents(sessions: list[dict[str, Any]] | None) -> dict[str, int]:
    """Split currently running sessions into Basalt vs Cloud/Helium agents."""
    basalt = 0
    cloud_helium = 0
    for sess in sessions or ():
        if not isinstance(sess, dict):
            continue
        if str(sess.get("status") or "").strip().lower() != "running":
            continue
        if is_basalt_record(sess):
            basalt += 1
        else:
            cloud_helium += 1
    return {
        "active_basalt_agents": basalt,
        "active_cloud_helium_agents": cloud_helium,
        "active_total_agents": basalt + cloud_helium,
    }


# ---------------------------------------------------------------------------
# Bounded JSONL ring-buffer persistence
# ---------------------------------------------------------------------------

def _atomic_write_jsonl(path: pathlib.Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            for row in rows:
                fh.write(json.dumps(row, separators=(",", ":"), ensure_ascii=False) + "\n")
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def load_samples(
    *,
    path: pathlib.Path | None = None,
    window: str = "all",
    now: datetime.datetime | None = None,
    max_samples: int = DEFAULT_MAX_SAMPLES,
) -> list[dict[str, Any]]:
    """Load persisted telemetry samples from the ring buffer, optionally filtered by window."""
    target = pathlib.Path(path) if path is not None else default_telemetry_path()
    win = normalize_window(window)
    delta = _WINDOW_DELTAS[win]
    now_dt = _utc_now(now)
    cutoff = (now_dt - delta) if delta is not None else None

    with _TELEMETRY_LOCK:
        if not target.is_file():
            return []
        try:
            raw_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []

    parsed: list[dict[str, Any]] = []
    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("ts"):
            parsed.append(obj)

    if max_samples > 0 and len(parsed) > max_samples:
        parsed = parsed[-max_samples:]

    if cutoff is None:
        return parsed

    filtered: list[dict[str, Any]] = []
    for row in parsed:
        dt = parse_iso_utc(row.get("ts"))
        if dt is not None and dt >= cutoff:
            filtered.append(row)
    return filtered


def _counter_delta(cur: int | None, prev: int | None) -> int:
    if cur is None:
        return 0
    if prev is None:
        return 0
    if cur >= prev:
        return int(cur - prev)
    # Counter reset (e.g. Basalt restarted).
    return max(0, int(cur))


def append_sample(
    sample: dict[str, Any],
    *,
    path: pathlib.Path | None = None,
    max_samples: int = DEFAULT_MAX_SAMPLES,
) -> dict[str, Any]:
    """Append one sample to the bounded JSONL ring buffer and rotate if needed."""
    target = pathlib.Path(path) if path is not None else default_telemetry_path()
    cap = max(1, int(max_samples))
    with _TELEMETRY_LOCK:
        existing: list[dict[str, Any]] = []
        if target.is_file():
            try:
                for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict) and obj.get("ts"):
                            existing.append(obj)
                    except ValueError:
                        continue
            except OSError:
                existing = []

        # Compute counter deltas against the last persisted sample with a counter.
        prev_evictions: int | None = None
        prev_offload: int | None = None
        for row in reversed(existing):
            if prev_evictions is None and row.get("evictions_total") is not None:
                prev_evictions = _opt_int(row.get("evictions_total"))
            if prev_offload is None and row.get("cpu_offload_total") is not None:
                prev_offload = _opt_int(row.get("cpu_offload_total"))
            if prev_evictions is not None and prev_offload is not None:
                break

        rec = dict(sample)
        if "evictions_delta" not in rec or rec["evictions_delta"] is None:
            rec["evictions_delta"] = _counter_delta(_opt_int(rec.get("evictions_total")), prev_evictions)
        if "cpu_offload_delta" not in rec or rec["cpu_offload_delta"] is None:
            rec["cpu_offload_delta"] = _counter_delta(_opt_int(rec.get("cpu_offload_total")), prev_offload)

        existing.append(rec)
        if len(existing) > cap:
            existing = existing[-cap:]
            _atomic_write_jsonl(target, existing)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with target.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(rec, separators=(",", ":"), ensure_ascii=False) + "\n")
            except OSError:
                _atomic_write_jsonl(target, existing)
        return rec


def collect_sample(
    *,
    sessions: list[dict[str, Any]] | None = None,
    basalt_url: str | None = None,
    timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    http_get: Callable[[str, float], tuple[int, str]] | None = None,
    path: pathlib.Path | None = None,
    max_samples: int = DEFAULT_MAX_SAMPLES,
    persist: bool = True,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Poll Basalt once, combine with active agent split, and optionally persist."""
    ts_str = format_iso_utc(now)
    polled = poll_basalt_endpoints(basalt_url=basalt_url, timeout_s=timeout_s, http_get=http_get)
    metrics = polled["metrics"]
    agents = count_active_agents(sessions)

    sample: dict[str, Any] = {
        "ts": ts_str,
        "basalt_online": bool(polled["basalt_online"]),
        "basalt_error": polled.get("basalt_error"),
        "kv_hit_rate_pct": metrics.get("kv_hit_rate_pct"),
        "evictions_delta": None,
        "evictions_total": metrics.get("evictions_total"),
        "cpu_offload_delta": None,
        "cpu_offload_total": metrics.get("cpu_offload_total"),
        "queued_or_preempted": int(metrics.get("queued_or_preempted") or 0),
        "decode_tok_s": metrics.get("decode_tok_s"),
        "vram_used_mib": metrics.get("vram_used_mib"),
        "vram_total_mib": metrics.get("vram_total_mib"),
        "ram_used_gib": metrics.get("ram_used_gib"),
        "ram_total_gib": metrics.get("ram_total_gib"),
        "active_basalt_agents": agents["active_basalt_agents"],
        "active_cloud_helium_agents": agents["active_cloud_helium_agents"],
        "active_total_agents": agents["active_total_agents"],
    }
    if persist:
        return append_sample(sample, path=path, max_samples=max_samples)
    sample["evictions_delta"] = 0
    sample["cpu_offload_delta"] = 0
    return sample


# ---------------------------------------------------------------------------
# Historical run-concurrency correlation buckets (meta.json-only scan)
# ---------------------------------------------------------------------------

def _classify_run_outcome(meta: dict[str, Any]) -> dict[str, bool]:
    """Classify a run's terminal/active outcome from meta.json fields alone.

    Mirrors ``server._infer_terminal_status`` for ``hit_max_turns`` across
    top-level, ``usage``, and nested ``usage.usage`` fields, and keeps
    ``partial`` distinct from ``failed`` / ``stopped`` so turn-cap runs do not
    inflate the red failure curve.
    """
    status = str(meta.get("status") or "").strip().lower()
    meta_usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    nested_usage = meta_usage.get("usage") if isinstance(meta_usage.get("usage"), dict) else {}

    stop_reasons = " ".join(
        str(v or "").strip().lower()
        for v in (
            meta.get("stop_reason"),
            meta.get("subtype"),
            meta.get("error_kind"),
            meta_usage.get("subtype"),
            meta_usage.get("stop_reason"),
            nested_usage.get("subtype"),
            nested_usage.get("stop_reason"),
        )
    )
    error_text = str(
        meta.get("error") or meta.get("last_error") or meta.get("blocker_summary") or ""
    ).strip().lower()

    max_turns = _opt_int(meta.get("max_turns"))
    num_turns = _opt_int(
        meta.get("turn_count")
        if meta.get("turn_count") is not None
        else (
            meta_usage.get("num_turns")
            if meta_usage.get("num_turns") is not None
            else nested_usage.get("num_turns")
        )
    )

    hit_max_turns = (
        bool(meta.get("hit_max_turns"))
        or bool(meta_usage.get("hit_max_turns"))
        or bool(nested_usage.get("hit_max_turns"))
        or status == "hit_max_turns"
        or "error_max_turns" in stop_reasons
        or "max_turns" in stop_reasons
        or "max turns" in error_text
        or "max_turns" in error_text
        or (
            max_turns is not None
            and max_turns > 0
            and num_turns is not None
            and num_turns >= max_turns
            and status not in _DONE_STATUSES
        )
    )
    failed = status in _FAILED_STATUSES
    stopped = status in _STOPPED_STATUSES
    partial = status in _PARTIAL_STATUSES
    blocked = status in _BLOCKED_STATUSES
    done = (status in _DONE_STATUSES) and not hit_max_turns

    return {
        "done": done,
        "failed": failed,
        "stopped": stopped,
        "partial": partial,
        "failed_stopped": failed or stopped,
        "blocked": blocked,
        "hit_max_turns": hit_max_turns,
    }


def _extract_meta_tok_s(meta: dict[str, Any]) -> float | None:
    """Extract genuine decode/generation tok/s from meta.json (never wall-clock duration_s)."""
    stats = meta.get("stats") if isinstance(meta.get("stats"), dict) else {}
    usage = meta.get("usage") if isinstance(meta.get("usage"), dict) else {}
    nested_usage = usage.get("usage") if isinstance(usage.get("usage"), dict) else {}

    for cand in (
        meta.get("tok_per_sec"),
        meta.get("decode_tok_s"),
        stats.get("tok_per_sec"),
        stats.get("decode_tok_s"),
        usage.get("tok_per_sec"),
        usage.get("decode_tok_s"),
        nested_usage.get("tok_per_sec"),
        nested_usage.get("decode_tok_s"),
    ):
        v = _opt_float(cand)
        if v is not None and v > 0:
            return round(v, 2)

    # Only derive a rate when an explicit generation-only duration is recorded;
    # total run wall-clock ``duration_s`` includes idle wait time across turns.
    gen_s = _first_num(stats, "gen_duration_s")
    if gen_s is None:
        gen_s = _first_num(meta, "gen_duration_s")
    if gen_s is None:
        gen_s = _first_num(usage, "gen_duration_s")
    if gen_s is None or gen_s <= 0:
        return None

    out_tokens = _first_num(stats, "output_tokens")
    if out_tokens is None:
        out_tokens = _first_num(nested_usage, "output_tokens")
    if out_tokens is None:
        out_tokens = _first_num(usage, "output_tokens")
    if out_tokens is None:
        out_tokens = _first_num(meta, "output_tokens")

    if out_tokens is not None and out_tokens > 0:
        return round(out_tokens / gen_s, 2)
    return None


def _meta_dirs_signature(runs_dirs: list[pathlib.Path] | tuple[pathlib.Path, ...]) -> tuple[Any, ...]:
    """Fast zero-open ``os.scandir`` fingerprint across all ``*.meta.json`` files."""
    sig_items: list[tuple[str, str, int, int]] = []
    for raw_dir in runs_dirs or ():
        rdir = pathlib.Path(raw_dir)
        if not rdir.is_dir():
            continue
        dir_key = str(rdir)
        try:
            with os.scandir(rdir) as it:
                for entry in it:
                    if not entry.name.endswith(".meta.json"):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    sig_items.append((dir_key, entry.name, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    sig_items.sort()
    return tuple(sig_items)


def scan_meta_runs(
    runs_dirs: list[pathlib.Path] | tuple[pathlib.Path, ...],
    *,
    window: str = "7d",
    now: datetime.datetime | None = None,
) -> list[dict[str, Any]]:
    """Fast ``*.meta.json``-only scan across runs directories (never touches ``.events.jsonl``)."""
    win = normalize_window(window)
    delta = _WINDOW_DELTAS[win]
    now_dt = _utc_now(now)
    cutoff_ts = (now_dt - delta).timestamp() if delta is not None else None
    now_ts = now_dt.timestamp()

    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for raw_dir in runs_dirs or ():
        rdir = pathlib.Path(raw_dir)
        if not rdir.is_dir():
            continue
        try:
            with os.scandir(rdir) as it:
                entries = [e for e in it if e.name.endswith(".meta.json")]
        except OSError:
            continue

        for entry in entries:
            stem_id = entry.name[: -len(".meta.json")]
            try:
                raw_text = pathlib.Path(entry.path).read_text(encoding="utf-8", errors="replace")
                meta = json.loads(raw_text)
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            run_id = str(meta.get("run_id") or stem_id)
            if run_id in seen_ids:
                continue
            seen_ids.add(run_id)

            start_dt = (
                parse_iso_utc(meta.get("started_at"))
                or parse_iso_utc(meta.get("created_at"))
                or parse_iso_utc(meta.get("updated_at"))
            )
            if start_dt is None:
                try:
                    start_dt = datetime.datetime.fromtimestamp(entry.stat().st_mtime, tz=datetime.timezone.utc)
                except OSError:
                    continue

            status = str(meta.get("status") or "").strip().lower()
            updated_dt = parse_iso_utc(meta.get("updated_at"))
            end_dt = (
                parse_iso_utc(meta.get("finished_at"))
                or parse_iso_utc(meta.get("completed_at"))
                or parse_iso_utc(meta.get("ended_at"))
            )
            if end_dt is None:
                if status == "running":
                    # Stale ghost `running` metas with no heartbeat for >1h are capped
                    # at their last `updated_at` (or `start_dt`) so abandoned runs never
                    # inflate peak concurrency for every subsequent run.
                    anchor_dt = updated_dt or start_dt
                    if (now_dt - anchor_dt).total_seconds() > _STALE_RUNNING_MAX_AGE_S:
                        end_dt = anchor_dt
                    else:
                        end_dt = now_dt
                else:
                    end_dt = updated_dt or start_dt

            start_ts = start_dt.timestamp()
            end_ts = max(start_ts, end_dt.timestamp())

            if cutoff_ts is not None and end_ts < cutoff_ts:
                continue
            dur_s = max(0.0, end_ts - start_ts)
            if dur_s == 0.0:
                meta_dur = _opt_float(meta.get("duration_s"))
                if meta_dur is not None and meta_dur > 0:
                    end_ts = start_ts + meta_dur

            outcome = _classify_run_outcome(meta)
            records.append({
                "run_id": run_id,
                "start_ts": start_ts,
                "end_ts": min(end_ts, now_ts) if status == "running" and end_ts > now_ts else end_ts,
                "is_basalt": is_basalt_record(meta),
                "tok_s": _extract_meta_tok_s(meta),
                **outcome,
            })

    return records


def compute_peak_overlaps(intervals: list[tuple[float, float]]) -> list[int]:
    """Return exact peak simultaneous overlap count (including self) for each ``(start, end)`` interval."""
    n = len(intervals)
    if n == 0:
        return []
    # Event tuple: (timestamp, kind, index) where kind 0=START runs before kind 1=END
    # so touching/identical intervals count as overlapping.
    events: list[tuple[float, int, int]] = []
    for idx, (s, e) in enumerate(intervals):
        start_v = float(s)
        end_v = max(start_v, float(e))
        events.append((start_v, 0, idx))
        events.append((end_v, 1, idx))
    events.sort(key=lambda ev: (ev[0], ev[1], ev[2]))

    peaks = [1] * n
    active: set[int] = set()
    for _ts, kind, idx in events:
        if kind == 0:
            active.add(idx)
            cur = len(active)
            for a_idx in active:
                if cur > peaks[a_idx]:
                    peaks[a_idx] = cur
        else:
            active.discard(idx)
    return peaks


def _bucket_index_for(concurrency: int, specs: tuple[tuple[str, int, int | None], ...]) -> int:
    c = max(1, int(concurrency))
    for i, (_label, lo, hi) in enumerate(specs):
        if c >= lo and (hi is None or c <= hi):
            return i
    return len(specs) - 1


def _build_bucket_series(
    runs: list[dict[str, Any]],
    peaks: list[int],
    specs: tuple[tuple[str, int, int | None], ...],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Aggregate runs into concurrency buckets and compute degradation knee annotations."""
    grouped: list[list[dict[str, Any]]] = [[] for _ in specs]
    for run, pk in zip(runs, peaks):
        grouped[_bucket_index_for(pk, specs)].append(run)

    buckets: list[dict[str, Any]] = []
    baseline_tok_s: float | None = None

    for (label, lo, hi), group in zip(specs, grouped):
        count = len(group)
        if count == 0:
            buckets.append({
                "label": label,
                "min_concurrency": lo,
                "max_concurrency": hi,
                "runs": 0,
                "done_count": 0,
                "failed_count": 0,
                "stopped_count": 0,
                "partial_count": 0,
                "blocked_count": 0,
                "hit_max_turns_count": 0,
                "done_pct": None,
                "failed_pct": None,
                "stopped_pct": None,
                "partial_pct": None,
                "failed_stopped_pct": None,
                "blocked_pct": None,
                "hit_max_turns_pct": None,
                "median_tok_s": None,
                "knee_annotation": None,
            })
            continue

        done_c = sum(1 for r in group if r["done"])
        failed_c = sum(1 for r in group if r["failed"])
        stopped_c = sum(1 for r in group if r["stopped"])
        partial_c = sum(1 for r in group if r.get("partial"))
        failed_stopped_c = sum(1 for r in group if r["failed_stopped"])
        blocked_c = sum(1 for r in group if r["blocked"])
        hmt_c = sum(1 for r in group if r["hit_max_turns"])
        tok_vals = [r["tok_s"] for r in group if r.get("tok_s") is not None and r["tok_s"] > 0]
        med_tok = round(float(statistics.median(tok_vals)), 2) if tok_vals else None

        if baseline_tok_s is None and med_tok is not None and lo <= 2:
            baseline_tok_s = med_tok

        buckets.append({
            "label": label,
            "min_concurrency": lo,
            "max_concurrency": hi,
            "runs": count,
            "done_count": done_c,
            "failed_count": failed_c,
            "stopped_count": stopped_c,
            "partial_count": partial_c,
            "blocked_count": blocked_c,
            "hit_max_turns_count": hmt_c,
            "done_pct": round((done_c / count) * 100.0, 1),
            "failed_pct": round((failed_c / count) * 100.0, 1),
            "stopped_pct": round((stopped_c / count) * 100.0, 1),
            "partial_pct": round((partial_c / count) * 100.0, 1),
            "failed_stopped_pct": round((failed_stopped_c / count) * 100.0, 1),
            "blocked_pct": round((blocked_c / count) * 100.0, 1),
            "hit_max_turns_pct": round((hmt_c / count) * 100.0, 1),
            "median_tok_s": med_tok,
            "knee_annotation": None,
        })

    # If low-concurrency buckets had no tok/s samples, fall back to the first populated tok/s bucket.
    if baseline_tok_s is None:
        for b in buckets:
            if b["median_tok_s"] is not None:
                baseline_tok_s = b["median_tok_s"]
                break

    first_knee: dict[str, Any] | None = None
    for idx, b in enumerate(buckets):
        if b["runs"] == 0:
            continue
        reasons: list[str] = []
        fs_pct = b["failed_stopped_pct"] or 0.0
        tok_drop_pct: float | None = None

        if fs_pct >= FAILURE_REDLINE_PCT and (b["runs"] >= 2 or fs_pct >= 50.0):
            reasons.append(f"failure redline ({fs_pct:.1f}% failed+stopped)")

        if (
            idx > 0
            and baseline_tok_s is not None
            and baseline_tok_s > 0
            and b["median_tok_s"] is not None
            and b["median_tok_s"] <= baseline_tok_s * TOK_S_DROP_RATIO
        ):
            tok_drop_pct = round((1.0 - (b["median_tok_s"] / baseline_tok_s)) * 100.0, 1)
            reasons.append(f"tok/s drop (-{tok_drop_pct:.0f}% vs baseline)")

        if reasons:
            ann = "Degradation knee: " + " & ".join(reasons)
            b["knee_annotation"] = ann
            if first_knee is None:
                first_knee = {
                    "bucket_label": b["label"],
                    "reason": ann,
                    "failed_stopped_pct": fs_pct,
                    "tok_s_drop_pct": tok_drop_pct,
                    "runs": b["runs"],
                }

    return buckets, first_knee


def _resolve_policy_ceilings() -> dict[str, dict[str, str]]:
    """Read current Basalt and workstation fleet caps dynamically (read-only)."""
    basalt_cap = 4
    fleet_cap = 10
    try:
        import basalt_slots as _bs  # noqa: PLC0415

        cfg = _bs.read_local_basalt_cap_config()
        val = _opt_int(cfg.get("max_concurrent") if isinstance(cfg, dict) else None)
        if val is not None and val >= 1:
            basalt_cap = val
    except Exception:
        pass
    try:
        import fleet_planner as _fp  # noqa: PLC0415

        val = _opt_int(getattr(_fp, "DEFAULT_MAX_TOTAL_ACTIVE_AGENTS", None))
        if val is not None and val >= 1:
            fleet_cap = val
    except Exception:
        pass

    basalt_bucket = BASALT_BUCKET_SPECS[_bucket_index_for(basalt_cap, BASALT_BUCKET_SPECS)][0]
    fleet_bucket = FLEET_BUCKET_SPECS[_bucket_index_for(fleet_cap, FLEET_BUCKET_SPECS)][0]
    basalt_label = (
        f"2B/2R Basalt ceiling ({basalt_cap})" if basalt_cap == 4 else f"Basalt ceiling ({basalt_cap})"
    )
    return {
        "basalt_slots": {"bucket_label": basalt_bucket, "label": basalt_label},
        "total_fleet": {"bucket_label": fleet_bucket, "label": f"{fleet_cap}-agent cap"},
    }


def compute_concurrency_buckets(
    runs_dirs: list[pathlib.Path] | tuple[pathlib.Path, ...],
    *,
    window: str = "7d",
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Compute Basalt-slot and Total-Fleet concurrency correlation buckets from meta.json files.

    Cached by a zero-open ``os.scandir`` fingerprint of ``*.meta.json`` files so
    repeated Usage-tab loads avoid re-parsing hundreds of metadata files.
    """
    win = normalize_window(window)
    ceilings = _resolve_policy_ceilings()
    sig = _meta_dirs_signature(runs_dirs)
    now_bucket = (
        int(_utc_now(now).timestamp() // _BUCKETS_NOW_QUANTUM_S)
        if now is None
        else int(_utc_now(now).timestamp())
    )
    cache_key = (win, sig, now_bucket)

    with _BUCKETS_CACHE_LOCK:
        cached = _BUCKETS_CACHE.get(cache_key)
        if cached is not None:
            result = copy.deepcopy(cached)
            result["ceilings"] = ceilings
            return result

    all_runs = scan_meta_runs(runs_dirs, window=win, now=now)
    basalt_runs = [r for r in all_runs if r["is_basalt"]]

    fleet_peaks = compute_peak_overlaps([(r["start_ts"], r["end_ts"]) for r in all_runs])
    basalt_peaks = compute_peak_overlaps([(r["start_ts"], r["end_ts"]) for r in basalt_runs])

    basalt_buckets, basalt_knee = _build_bucket_series(basalt_runs, basalt_peaks, BASALT_BUCKET_SPECS)
    fleet_buckets, fleet_knee = _build_bucket_series(all_runs, fleet_peaks, FLEET_BUCKET_SPECS)

    payload = {
        "basalt_slots": basalt_buckets,
        "total_fleet": fleet_buckets,
        "ceilings": ceilings,
        "knees": {
            "basalt_slots": basalt_knee,
            "total_fleet": fleet_knee,
        },
        "failure_redline_pct": FAILURE_REDLINE_PCT,
        "total_runs_analyzed": len(all_runs),
        "basalt_runs_analyzed": len(basalt_runs),
    }

    with _BUCKETS_CACHE_LOCK:
        if len(_BUCKETS_CACHE) >= _BUCKETS_CACHE_MAX_ENTRIES:
            _BUCKETS_CACHE.pop(next(iter(_BUCKETS_CACHE)))
        _BUCKETS_CACHE[cache_key] = copy.deepcopy(payload)

    return payload


# ---------------------------------------------------------------------------
# Full /api/usage/scaling report builder
# ---------------------------------------------------------------------------

def clamp_timeline_limit(limit: Any, default: int = DEFAULT_TIMELINE_LIMIT) -> int:
    """Normalize a requested timeline point limit into ``[1, MAX_TIMELINE_LIMIT]``."""
    if limit is None or limit == "":
        return max(1, min(MAX_TIMELINE_LIMIT, int(default)))
    try:
        parsed = int(limit)
    except (TypeError, ValueError):
        return max(1, min(MAX_TIMELINE_LIMIT, int(default)))
    if parsed <= 0:
        return max(1, min(MAX_TIMELINE_LIMIT, int(default)))
    return max(1, min(MAX_TIMELINE_LIMIT, parsed))


def summarize_timeline(samples: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute aggregate summary metrics over the full raw window before downsampling."""
    rows = [r for r in (samples or ()) if isinstance(r, dict)]
    kv_vals = [v for r in rows if (v := _opt_float(r.get("kv_hit_rate_pct"))) is not None]
    tok_vals = [v for r in rows if (v := _opt_float(r.get("decode_tok_s"))) is not None and v >= 0]
    ev_sum = sum(max(0, _opt_int(r.get("evictions_delta")) or 0) for r in rows)
    off_sum = sum(max(0, _opt_int(r.get("cpu_offload_delta")) or 0) for r in rows)
    peak_basalt = max((_opt_int(r.get("active_basalt_agents")) or 0 for r in rows), default=0)
    peak_total = max((_opt_int(r.get("active_total_agents")) or 0 for r in rows), default=0)
    return {
        "samples_in_window": len(rows),
        "avg_kv_hit_rate_pct": _round_opt(sum(kv_vals) / len(kv_vals), 1) if kv_vals else None,
        "min_kv_hit_rate_pct": _round_opt(min(kv_vals), 1) if kv_vals else None,
        "avg_decode_tok_s": _round_opt(sum(tok_vals) / len(tok_vals), 1) if tok_vals else None,
        "total_evictions_delta": int(ev_sum),
        "total_cpu_offload_delta": int(off_sum),
        "peak_basalt_agents": int(peak_basalt),
        "peak_total_agents": int(peak_total),
    }


def downsample_timeline(
    samples: list[dict[str, Any]],
    limit: int = DEFAULT_TIMELINE_LIMIT,
) -> tuple[list[dict[str, Any]], bool]:
    """Bound timeline length while preserving endpoints and KV-thrash spikes.

    Always retains the first and last samples verbatim. Interior samples are
    partitioned into ``limit - 2`` buckets; each bucket selects the sample with
    the largest eviction/CPU-offload spike (falling back to the bucket midpoint)
    and rolls up the bucket's ``evictions_delta`` and ``cpu_offload_delta`` so
    no thrash spike disappears when downsampling a 2,000-sample ring buffer to
    ``<100 KB``.
    """
    if not samples:
        return [], False
    cap = max(1, int(limit))
    n = len(samples)
    if n <= cap:
        return list(samples), False
    if cap == 1:
        return [dict(samples[-1])], True
    if cap == 2:
        return [dict(samples[0]), dict(samples[-1])], True

    out: list[dict[str, Any]] = [dict(samples[0])]
    interior = samples[1:-1]
    buckets = cap - 2
    m = len(interior)
    for bi in range(buckets):
        lo = (bi * m) // buckets
        hi = ((bi + 1) * m) // buckets
        if hi <= lo:
            hi = min(m, lo + 1)
        chunk = interior[lo:hi]
        if not chunk:
            continue
        mid_idx = len(chunk) // 2
        best_idx = mid_idx
        best_score = (-1, -1, 0)
        ev_sum = 0
        off_sum = 0
        for idx, row in enumerate(chunk):
            ev = max(0, _opt_int(row.get("evictions_delta")) or 0)
            off = max(0, _opt_int(row.get("cpu_offload_delta")) or 0)
            q_pre = max(0, _opt_int(row.get("queued_or_preempted")) or 0)
            ev_sum += ev
            off_sum += off
            spike = ev + off
            score = (spike, q_pre, -abs(idx - mid_idx))
            if spike > 0 and score > best_score:
                best_score = score
                best_idx = idx
        rep = dict(chunk[best_idx])
        rep["evictions_delta"] = ev_sum
        rep["cpu_offload_delta"] = off_sum
        out.append(rep)
    out.append(dict(samples[-1]))
    return out, True


def build_scaling_report(
    *,
    window: str = "7d",
    runs_dirs: list[pathlib.Path] | tuple[pathlib.Path, ...] = (),
    sessions: list[dict[str, Any]] | None = None,
    telemetry_path: pathlib.Path | None = None,
    basalt_url: str | None = None,
    timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    http_get: Callable[[str, float], tuple[int, str]] | None = None,
    max_samples: int = DEFAULT_MAX_SAMPLES,
    timeline_limit: int | None = DEFAULT_TIMELINE_LIMIT,
    force_poll: bool = False,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Build the full JSON payload for ``GET /api/usage/scaling?window=...``."""
    win = normalize_window(window)
    now_dt = _utc_now(now)
    base_url = get_basalt_base_url(basalt_url)

    latest: dict[str, Any] | None = None
    use_cache = (http_get is None and telemetry_path is None and now is None and not force_poll)
    if use_cache:
        with _POLL_CACHE_LOCK:
            if (
                _POLL_CACHE["sample"] is not None
                and (time.monotonic() - _POLL_CACHE["ts"]) < DEFAULT_REQUEST_CACHE_TTL_S
            ):
                latest = dict(_POLL_CACHE["sample"])

    if latest is None:
        latest = collect_sample(
            sessions=sessions,
            basalt_url=base_url,
            timeout_s=timeout_s,
            http_get=http_get,
            path=telemetry_path,
            max_samples=max_samples,
            persist=True,
            now=now_dt,
        )
        if use_cache:
            with _POLL_CACHE_LOCK:
                _POLL_CACHE["ts"] = time.monotonic()
                _POLL_CACHE["sample"] = dict(latest)

    raw_timeline = load_samples(path=telemetry_path, window=win, now=now_dt, max_samples=max_samples)
    eff_limit = clamp_timeline_limit(timeline_limit, default=DEFAULT_TIMELINE_LIMIT)
    summary = summarize_timeline(raw_timeline)
    timeline, downsampled = downsample_timeline(raw_timeline, eff_limit)
    buckets = compute_concurrency_buckets(runs_dirs, window=win, now=now_dt)

    return {
        "ok": True,
        "window": win,
        "generated_at": format_iso_utc(now_dt),
        "basalt_online": bool(latest.get("basalt_online")),
        "basalt_url": base_url,
        "basalt_error": latest.get("basalt_error"),
        "latest": latest,
        "timeline": timeline,
        "timeline_count": len(timeline),
        "timeline_total": len(raw_timeline),
        "timeline_limit": eff_limit,
        "timeline_downsampled": downsampled,
        "summary": summary,
        "ring_buffer_max": int(max_samples),
        "concurrency_buckets": buckets,
    }


def build_demo_scaling_report(
    window: str = "7d",
    now: datetime.datetime | None = None,
    timeline_limit: int | None = DEFAULT_TIMELINE_LIMIT,
) -> dict[str, Any]:
    """Return a realistic synthetic scaling report for ``--demo-data`` mode."""
    win = normalize_window(window)
    now_dt = _utc_now(now)
    steps = 18 if win == "24h" else (28 if win == "7d" else 36)
    step_s = (24 * 3600 // steps) if win == "24h" else (7 * 24 * 3600 // steps)

    timeline: list[dict[str, Any]] = []
    ev_tot = 4
    off_tot = 1
    for i in range(steps):
        t_dt = now_dt - datetime.timedelta(seconds=step_s * (steps - 1 - i))
        spike = (i == steps - 6)
        basalt_n = 5 if spike else (2 + (i % 3))
        cloud_n = 3 + (i % 4)
        ev_d = 3 if spike else (1 if i % 7 == 0 else 0)
        off_d = 2 if spike else 0
        ev_tot += ev_d
        off_tot += off_d
        timeline.append({
            "ts": format_iso_utc(t_dt),
            "basalt_online": True,
            "basalt_error": None,
            "kv_hit_rate_pct": round(61.5 if spike else (84.0 + (i % 6) * 2.1), 1),
            "evictions_delta": ev_d,
            "evictions_total": ev_tot,
            "cpu_offload_delta": off_d,
            "cpu_offload_total": off_tot,
            "queued_or_preempted": 2 if spike else 0,
            "decode_tok_s": round(28.4 if spike else (52.0 + (i % 5) * 2.4), 1),
            "vram_used_mib": 29800.0 if spike else 23400.0,
            "vram_total_mib": 32607.0,
            "ram_used_gib": 54.2 if spike else 41.8,
            "ram_total_gib": 128.0,
            "active_basalt_agents": basalt_n,
            "active_cloud_helium_agents": cloud_n,
            "active_total_agents": basalt_n + cloud_n,
        })

    basalt_buckets = [
        {"label": "1", "min_concurrency": 1, "max_concurrency": 1, "runs": 14, "done_count": 13, "failed_count": 0, "stopped_count": 0, "partial_count": 0, "blocked_count": 1, "hit_max_turns_count": 0, "done_pct": 92.9, "failed_pct": 0.0, "stopped_pct": 0.0, "partial_pct": 0.0, "failed_stopped_pct": 0.0, "blocked_pct": 7.1, "hit_max_turns_pct": 0.0, "median_tok_s": 61.2, "knee_annotation": None},
        {"label": "2", "min_concurrency": 2, "max_concurrency": 2, "runs": 22, "done_count": 20, "failed_count": 1, "stopped_count": 0, "partial_count": 0, "blocked_count": 1, "hit_max_turns_count": 0, "done_pct": 90.9, "failed_pct": 4.5, "stopped_pct": 0.0, "partial_pct": 0.0, "failed_stopped_pct": 4.5, "blocked_pct": 4.5, "hit_max_turns_pct": 0.0, "median_tok_s": 57.4, "knee_annotation": None},
        {"label": "3", "min_concurrency": 3, "max_concurrency": 3, "runs": 18, "done_count": 15, "failed_count": 1, "stopped_count": 1, "partial_count": 0, "blocked_count": 1, "hit_max_turns_count": 0, "done_pct": 83.3, "failed_pct": 5.6, "stopped_pct": 5.6, "partial_pct": 0.0, "failed_stopped_pct": 11.1, "blocked_pct": 5.6, "hit_max_turns_pct": 0.0, "median_tok_s": 50.8, "knee_annotation": None},
        {"label": "4", "min_concurrency": 4, "max_concurrency": 4, "runs": 15, "done_count": 12, "failed_count": 1, "stopped_count": 1, "partial_count": 1, "blocked_count": 1, "hit_max_turns_count": 1, "done_pct": 80.0, "failed_pct": 6.7, "stopped_pct": 6.7, "partial_pct": 6.7, "failed_stopped_pct": 13.3, "blocked_pct": 6.7, "hit_max_turns_pct": 6.7, "median_tok_s": 44.5, "knee_annotation": None},
        {"label": "5", "min_concurrency": 5, "max_concurrency": 5, "runs": 9, "done_count": 5, "failed_count": 2, "stopped_count": 1, "partial_count": 1, "blocked_count": 1, "hit_max_turns_count": 2, "done_pct": 55.6, "failed_pct": 22.2, "stopped_pct": 11.1, "partial_pct": 11.1, "failed_stopped_pct": 33.3, "blocked_pct": 11.1, "hit_max_turns_pct": 22.2, "median_tok_s": 31.2, "knee_annotation": "Degradation knee: failure redline (33.3% failed+stopped) & tok/s drop (-49% vs baseline)"},
        {"label": "6+", "min_concurrency": 6, "max_concurrency": None, "runs": 4, "done_count": 1, "failed_count": 2, "stopped_count": 1, "partial_count": 0, "blocked_count": 0, "hit_max_turns_count": 1, "done_pct": 25.0, "failed_pct": 50.0, "stopped_pct": 25.0, "partial_pct": 0.0, "failed_stopped_pct": 75.0, "blocked_pct": 0.0, "hit_max_turns_pct": 25.0, "median_tok_s": 19.6, "knee_annotation": "Degradation knee: failure redline (75.0% failed+stopped) & tok/s drop (-68% vs baseline)"},
    ]
    fleet_buckets = [
        {"label": "1..2", "min_concurrency": 1, "max_concurrency": 2, "runs": 18, "done_count": 17, "failed_count": 0, "stopped_count": 0, "partial_count": 0, "blocked_count": 1, "hit_max_turns_count": 0, "done_pct": 94.4, "failed_pct": 0.0, "stopped_pct": 0.0, "partial_pct": 0.0, "failed_stopped_pct": 0.0, "blocked_pct": 5.6, "hit_max_turns_pct": 0.0, "median_tok_s": 58.0, "knee_annotation": None},
        {"label": "3..4", "min_concurrency": 3, "max_concurrency": 4, "runs": 26, "done_count": 23, "failed_count": 1, "stopped_count": 1, "partial_count": 0, "blocked_count": 1, "hit_max_turns_count": 0, "done_pct": 88.5, "failed_pct": 3.8, "stopped_pct": 3.8, "partial_pct": 0.0, "failed_stopped_pct": 7.7, "blocked_pct": 3.8, "hit_max_turns_pct": 0.0, "median_tok_s": 54.1, "knee_annotation": None},
        {"label": "5..6", "min_concurrency": 5, "max_concurrency": 6, "runs": 24, "done_count": 20, "failed_count": 1, "stopped_count": 1, "partial_count": 1, "blocked_count": 2, "hit_max_turns_count": 1, "done_pct": 83.3, "failed_pct": 4.2, "stopped_pct": 4.2, "partial_pct": 4.2, "failed_stopped_pct": 8.3, "blocked_pct": 8.3, "hit_max_turns_pct": 4.2, "median_tok_s": 49.5, "knee_annotation": None},
        {"label": "7..8", "min_concurrency": 7, "max_concurrency": 8, "runs": 20, "done_count": 16, "failed_count": 2, "stopped_count": 1, "partial_count": 1, "blocked_count": 1, "hit_max_turns_count": 1, "done_pct": 80.0, "failed_pct": 10.0, "stopped_pct": 5.0, "partial_pct": 5.0, "failed_stopped_pct": 15.0, "blocked_pct": 5.0, "hit_max_turns_pct": 5.0, "median_tok_s": 45.2, "knee_annotation": None},
        {"label": "9..10", "min_concurrency": 9, "max_concurrency": 10, "runs": 14, "done_count": 10, "failed_count": 2, "stopped_count": 1, "partial_count": 1, "blocked_count": 1, "hit_max_turns_count": 2, "done_pct": 71.4, "failed_pct": 14.3, "stopped_pct": 7.1, "partial_pct": 7.1, "failed_stopped_pct": 21.4, "blocked_pct": 7.1, "hit_max_turns_pct": 14.3, "median_tok_s": 41.0, "knee_annotation": None},
        {"label": "11..14", "min_concurrency": 11, "max_concurrency": 14, "runs": 10, "done_count": 6, "failed_count": 2, "stopped_count": 1, "partial_count": 1, "blocked_count": 1, "hit_max_turns_count": 2, "done_pct": 60.0, "failed_pct": 20.0, "stopped_pct": 10.0, "partial_pct": 10.0, "failed_stopped_pct": 30.0, "blocked_pct": 10.0, "hit_max_turns_pct": 20.0, "median_tok_s": 33.4, "knee_annotation": "Degradation knee: failure redline (30.0% failed+stopped) & tok/s drop (-42% vs baseline)"},
        {"label": "15..20", "min_concurrency": 15, "max_concurrency": 20, "runs": 4, "done_count": 1, "failed_count": 2, "stopped_count": 1, "partial_count": 0, "blocked_count": 0, "hit_max_turns_count": 1, "done_pct": 25.0, "failed_pct": 50.0, "stopped_pct": 25.0, "partial_pct": 0.0, "failed_stopped_pct": 75.0, "blocked_pct": 0.0, "hit_max_turns_pct": 25.0, "median_tok_s": 24.0, "knee_annotation": "Degradation knee: failure redline (75.0% failed+stopped) & tok/s drop (-59% vs baseline)"},
        {"label": "20+", "min_concurrency": 21, "max_concurrency": None, "runs": 0, "done_count": 0, "failed_count": 0, "stopped_count": 0, "partial_count": 0, "blocked_count": 0, "hit_max_turns_count": 0, "done_pct": None, "failed_pct": None, "stopped_pct": None, "partial_pct": None, "failed_stopped_pct": None, "blocked_pct": None, "hit_max_turns_pct": None, "median_tok_s": None, "knee_annotation": None},
    ]

    eff_limit = clamp_timeline_limit(timeline_limit, default=DEFAULT_TIMELINE_LIMIT)
    demo_summary = summarize_timeline(timeline)
    trimmed_timeline, downsampled = downsample_timeline(timeline, eff_limit)

    return {
        "ok": True,
        "window": win,
        "generated_at": format_iso_utc(now_dt),
        "basalt_online": True,
        "basalt_url": DEFAULT_BASALT_URL,
        "basalt_error": None,
        "latest": timeline[-1],
        "timeline": trimmed_timeline,
        "timeline_count": len(trimmed_timeline),
        "timeline_total": len(timeline),
        "timeline_limit": eff_limit,
        "timeline_downsampled": downsampled,
        "summary": demo_summary,
        "ring_buffer_max": DEFAULT_MAX_SAMPLES,
        "concurrency_buckets": {
            "basalt_slots": basalt_buckets,
            "total_fleet": fleet_buckets,
            "ceilings": {
                "basalt_slots": {"bucket_label": "4", "label": "2B/2R Basalt ceiling (4)"},
                "total_fleet": {"bucket_label": "9..10", "label": "10-agent cap"},
            },
            "knees": {
                "basalt_slots": {"bucket_label": "5", "reason": basalt_buckets[4]["knee_annotation"], "failed_stopped_pct": 33.3, "tok_s_drop_pct": 49.0, "runs": 9},
                "total_fleet": {"bucket_label": "11..14", "reason": fleet_buckets[5]["knee_annotation"], "failed_stopped_pct": 30.0, "tok_s_drop_pct": 42.4, "runs": 10},
            },
            "failure_redline_pct": FAILURE_REDLINE_PCT,
            "total_runs_analyzed": 116,
            "basalt_runs_analyzed": 82,
        },
    }


# ---------------------------------------------------------------------------
# Background sampler thread (optional, started by server.py main())
# ---------------------------------------------------------------------------

class ScalingTelemetryPoller:
    """Lightweight daemon thread that samples Basalt + active agents periodically."""

    def __init__(
        self,
        *,
        get_sessions: Callable[[], list[dict[str, Any]]] | None = None,
        interval_s: float = DEFAULT_POLL_INTERVAL_S,
        timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
        telemetry_path: pathlib.Path | None = None,
    ) -> None:
        self._get_sessions = get_sessions
        self._interval_s = max(2.0, float(interval_s))
        self._timeout_s = min(MAX_POLL_TIMEOUT_S, max(0.05, float(timeout_s)))
        self._telemetry_path = telemetry_path
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="wolfeden-scaling-telemetry",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        with self._lock:
            t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=max(0.0, float(timeout)))

    def _tick_once(self) -> None:
        sessions: list[dict[str, Any]] = []
        if callable(self._get_sessions):
            try:
                sessions = list(self._get_sessions() or [])
            except Exception:
                sessions = []
        sample = collect_sample(
            sessions=sessions,
            timeout_s=self._timeout_s,
            path=self._telemetry_path,
            persist=True,
        )
        with _POLL_CACHE_LOCK:
            _POLL_CACHE["ts"] = time.monotonic()
            _POLL_CACHE["sample"] = dict(sample)

    def _run_loop(self) -> None:
        # Small initial delay so server startup stays instantaneous.
        if self._stop_event.wait(2.0):
            return
        while not self._stop_event.is_set():
            try:
                self._tick_once()
            except Exception:
                pass
            if self._stop_event.wait(self._interval_s):
                break
