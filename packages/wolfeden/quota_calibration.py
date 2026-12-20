"""Multi-device quota-delta burn-rate calibration & plan-baseline floor guard (wp-u06).

Maintains a bounded rolling ring buffer of ``(ts_utc_iso, live_pct, provider)``
quota snapshots persisted atomically to a sandboxable JSON file so WolfeDen can:

1. Compute ``burn_rate_pct_per_day`` directly from ``delta live_pct / delta t``
   across monotonic snapshots within the active quota window (automatically
   discarding prior-window points across quota resets).
2. Guard ``_weekly_limit_for_platform`` against shrinking below the configured
   or plan-baseline weekly ceiling whenever ``local_weekly_usd << live_pct``
   (e.g. when the user also uses Claude / Antigravity / Codex on a laptop,
   phone, or web client).
3. Quantify and surface ``other_device_share_pct`` and ``other_device_note``
   for the Usage API and UI.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import pathlib
import secrets
import threading
import time
from typing import Any

# ---------------------------------------------------------------------------
# Constants & Sandboxable Paths
# ---------------------------------------------------------------------------

DEFAULT_QUOTA_HISTORY_PATH = pathlib.Path.home() / ".claude" / "wolfeden-quota-history.json"
SUPPORTED_PROVIDERS = ("claude", "antigravity", "codex")
MAX_SNAPSHOTS_PER_PROVIDER = 200

# Minimum elapsed span (5 minutes) and minimum positive delta (0.1%) required
# before preferring quota-delta burn rate over local spend-based pace.
MIN_DELTA_SECONDS = 300.0
MIN_DELTA_PCT = 0.1
DEDUP_MIN_INTERVAL_SECONDS = 60.0
PREFERRED_LOOKBACK_SECONDS = 24.0 * 3600.0
MAX_WINDOW_AGE_SECONDS = 7.0 * 86400.0

# Drop threshold (%) that signals a quota window reset between two readings.
# Kept well above minor rolling-window jitter / rounding (~0.1-1%) so small
# intra-window dips (e.g. 40.6% -> 39.8%) are never misclassified as resets.
WINDOW_RESET_DROP_PCT = 5.0
RESET_TS_SHIFT_SECONDS = 3600.0

# Minimum other-device share (%) considered non-trivial for UI display.
OTHER_DEVICE_THRESHOLD_PCT = 5.0

_HISTORY_LOCK = threading.RLock()


def _resolve_history_path(history_path: pathlib.Path | str | None = None) -> pathlib.Path:
    if history_path is not None:
        return pathlib.Path(history_path)
    env_override = os.environ.get("WOLFEPACK_QUOTA_HISTORY_FILE", "").strip()
    if env_override:
        return pathlib.Path(env_override).expanduser()
    return DEFAULT_QUOTA_HISTORY_PATH


def _iso_utc(epoch: float) -> str:
    dt = datetime.datetime.fromtimestamp(float(epoch), datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_epoch(raw: Any) -> float | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


# ---------------------------------------------------------------------------
# Rolling Ring Buffer Persistence
# ---------------------------------------------------------------------------


def _empty_store() -> dict[str, list[dict[str, Any]]]:
    return {p: [] for p in SUPPORTED_PROVIDERS}


def _sanitize_entry(raw: Any, provider_hint: str = "") -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    prov = str(raw.get("provider") or provider_hint or "").strip().lower()
    if prov not in SUPPORTED_PROVIDERS:
        return None
    ts_str = str(raw.get("ts") or "").strip()
    ts_ep = _parse_iso_epoch(ts_str)
    if ts_ep is None:
        return None
    try:
        pct = float(raw.get("live_pct"))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(pct) or pct < 0.0 or pct > 200.0:
        return None
    resets = str(raw.get("resets_at") or "").strip() or None
    entry: dict[str, Any] = {
        "ts": _iso_utc(ts_ep),
        "live_pct": round(pct, 2),
        "provider": prov,
    }
    if resets:
        entry["resets_at"] = resets
    return entry


def load_quota_history(history_path: pathlib.Path | str | None = None) -> dict[str, list[dict[str, Any]]]:
    """Load persisted rolling quota snapshots keyed by provider."""
    path = _resolve_history_path(history_path)
    out = _empty_store()
    with _HISTORY_LOCK:
        if not path.is_file():
            return out
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return out
    if not isinstance(raw, dict):
        return out
    by_prov = raw.get("providers") if isinstance(raw.get("providers"), dict) else raw
    for prov in SUPPORTED_PROVIDERS:
        items = by_prov.get(prov)
        if not isinstance(items, list):
            continue
        cleaned = []
        for item in items:
            ent = _sanitize_entry(item, provider_hint=prov)
            if ent is not None:
                cleaned.append(ent)
        cleaned.sort(key=lambda e: _parse_iso_epoch(e["ts"]) or 0.0)
        out[prov] = cleaned[-MAX_SNAPSHOTS_PER_PROVIDER:]
    return out


def _save_quota_history(store: dict[str, list[dict[str, Any]]], path: pathlib.Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "max_per_provider": MAX_SNAPSHOTS_PER_PROVIDER,
        "providers": {
            prov: (store.get(prov) or [])[-MAX_SNAPSHOTS_PER_PROVIDER:]
            for prov in SUPPORTED_PROVIDERS
        },
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(path)


def record_quota_snapshot(
    provider: str,
    live_pct: float | int | None,
    *,
    ts_epoch: float | None = None,
    resets_at: str | None = None,
    history_path: pathlib.Path | str | None = None,
) -> bool:
    """Append a ``(ts_utc_iso, live_pct, provider)`` snapshot to the rolling ring buffer.

    Returns True if a new snapshot was persisted, False if skipped/invalid.
    """
    prov = str(provider or "").strip().lower()
    if prov not in SUPPORTED_PROVIDERS or live_pct is None:
        return False
    try:
        pct = float(live_pct)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(pct) or pct < 0.0 or pct > 200.0:
        return False
    pct = round(pct, 2)
    now = time.time() if ts_epoch is None else float(ts_epoch)
    resets = str(resets_at or "").strip() or None
    path = _resolve_history_path(history_path)

    with _HISTORY_LOCK:
        store = load_quota_history(path)
        items = list(store.get(prov) or [])
        if items:
            last = items[-1]
            last_ep = _parse_iso_epoch(last.get("ts"))
            last_pct = float(last.get("live_pct") or 0.0)
            last_resets = str(last.get("resets_at") or "").strip() or None
            if (
                last_ep is not None
                and abs(now - last_ep) < DEDUP_MIN_INTERVAL_SECONDS
                and abs(pct - last_pct) < 0.05
                and resets == last_resets
            ):
                return False
        entry: dict[str, Any] = {
            "ts": _iso_utc(now),
            "live_pct": pct,
            "provider": prov,
        }
        if resets:
            entry["resets_at"] = resets
        items.append(entry)
        items.sort(key=lambda e: _parse_iso_epoch(e["ts"]) or 0.0)
        store[prov] = items[-MAX_SNAPSHOTS_PER_PROVIDER:]
        try:
            _save_quota_history(store, path)
        except OSError:
            return False
    return True


# ---------------------------------------------------------------------------
# Quota-Delta Burn-Rate Calculator (Window-Reset Aware)
# ---------------------------------------------------------------------------


def _same_quota_window(older: tuple[float, float, str | None], newer: tuple[float, float, str | None]) -> bool:
    """Return False when a real quota reset (large drop or reset-cycle shift) occurred."""
    _t0, pct0, r0 = older
    _t1, pct1, r1 = newer
    drop = pct0 - pct1
    # Check reset timestamp shift first when both readings carry resets_at.
    if r0 and r1 and r0 != r1:
        ep0 = _parse_iso_epoch(r0)
        ep1 = _parse_iso_epoch(r1)
        if ep0 is not None and ep1 is not None and abs(ep1 - ep0) > RESET_TS_SHIFT_SECONDS:
            # A multi-hour shift in resets_at with any drop (or a >6h cycle rollover)
            # marks a new quota window; tiny sliding-window ticks stay contiguous.
            if drop > 0.5 or abs(ep1 - ep0) >= 6.0 * 3600.0:
                return False
    # Within the same reset cycle (or when resets_at is absent), only a substantial
    # drop (>= WINDOW_RESET_DROP_PCT) marks a window reset; minor jitter stays contiguous.
    if drop >= WINDOW_RESET_DROP_PCT:
        return False
    return True


def compute_delta_burn_rate(
    provider: str,
    *,
    now_epoch: float | None = None,
    current_live_pct: float | None = None,
    current_resets_at: str | None = None,
    history_path: pathlib.Path | str | None = None,
    snapshots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compute ``delta live_pct / delta t`` (%/day) across monotonic current-window snapshots.

    Ignores any snapshots prior to a quota window reset (where ``live_pct`` drops
    or ``resets_at`` shifts forward). Returns ``burn_rate_pct_per_day: None`` when
    fewer than 2 usable snapshots exist or elapsed delta is insufficient so the
    caller falls back cleanly to local spend-based pace.
    """
    prov = str(provider or "").strip().lower()
    empty = {
        "burn_rate_pct_per_day": None,
        "source": None,
        "sample_count": 0,
        "delta_pct": 0.0,
        "delta_hours": 0.0,
        "window_reset_detected": False,
    }
    if prov not in SUPPORTED_PROVIDERS:
        return empty

    raw_list = snapshots if snapshots is not None else load_quota_history(history_path).get(prov, [])
    now = time.time() if now_epoch is None else float(now_epoch)

    points: list[tuple[float, float, str | None]] = []
    for item in raw_list or []:
        ent = _sanitize_entry(item, provider_hint=prov)
        if ent is None:
            continue
        ep = _parse_iso_epoch(ent["ts"])
        if ep is None:
            continue
        # Ignore entries outside the 7d rolling window or far in the future.
        if ep > now + 60.0 or (now - ep) > MAX_WINDOW_AGE_SECONDS:
            continue
        points.append((ep, float(ent["live_pct"]), ent.get("resets_at")))

    # Optionally include the live reading at ``now`` if newer than persisted points.
    if current_live_pct is not None:
        try:
            cur_pct = float(current_live_pct)
        except (TypeError, ValueError):
            cur_pct = None
        if cur_pct is not None and math.isfinite(cur_pct) and 0.0 <= cur_pct <= 200.0:
            cur_resets = str(current_resets_at or "").strip() or None
            if not points or now > points[-1][0] + 1.0:
                points.append((now, round(cur_pct, 2), cur_resets))

    points.sort(key=lambda p: p[0])
    if len(points) < 2:
        empty["sample_count"] = len(points)
        return empty

    # Walk backwards from the newest reading and slice off any prior quota window.
    seg_start = len(points) - 1
    window_reset_detected = False
    while seg_start > 0:
        if _same_quota_window(points[seg_start - 1], points[seg_start]):
            seg_start -= 1
        else:
            window_reset_detected = True
            break

    seg = points[seg_start:]
    if len(seg) < 2:
        return {
            "burn_rate_pct_per_day": None,
            "source": None,
            "sample_count": len(seg),
            "delta_pct": 0.0,
            "delta_hours": 0.0,
            "window_reset_detected": window_reset_detected,
        }

    newest = seg[-1]
    # Prefer the earliest point within the last 24h that gives >= MIN_DELTA_SECONDS,
    # otherwise widen to the start of the current quota window segment.
    cutoff_24h = newest[0] - PREFERRED_LOOKBACK_SECONDS
    recent_candidates = [p for p in seg[:-1] if p[0] >= cutoff_24h and (newest[0] - p[0]) >= MIN_DELTA_SECONDS]
    if recent_candidates:
        anchor = recent_candidates[0]
    else:
        wide_candidates = [p for p in seg[:-1] if (newest[0] - p[0]) >= MIN_DELTA_SECONDS]
        if not wide_candidates:
            return {
                "burn_rate_pct_per_day": None,
                "source": None,
                "sample_count": len(seg),
                "delta_pct": round(max(0.0, newest[1] - seg[0][1]), 2),
                "delta_hours": round(max(0.0, newest[0] - seg[0][0]) / 3600.0, 2),
                "window_reset_detected": window_reset_detected,
            }
        anchor = wide_candidates[0]

    dt_seconds = newest[0] - anchor[0]
    delta_pct = newest[1] - anchor[1]
    if dt_seconds < MIN_DELTA_SECONDS or delta_pct < MIN_DELTA_PCT:
        return {
            "burn_rate_pct_per_day": None,
            "source": None,
            "sample_count": len(seg),
            "delta_pct": round(max(0.0, delta_pct), 2),
            "delta_hours": round(dt_seconds / 3600.0, 2),
            "window_reset_detected": window_reset_detected,
        }

    days = dt_seconds / 86400.0
    rate = round(delta_pct / days, 2)
    if not math.isfinite(rate) or rate <= 0.0:
        return empty
    return {
        "burn_rate_pct_per_day": rate,
        "source": "quota_delta",
        "sample_count": len(seg),
        "delta_pct": round(delta_pct, 2),
        "delta_hours": round(dt_seconds / 3600.0, 2),
        "window_reset_detected": window_reset_detected,
    }


# ---------------------------------------------------------------------------
# Plan-Baseline Calibration Floor Guard & Other-Device Share
# ---------------------------------------------------------------------------


def guard_weekly_limit_calibration(
    platform: str,
    *,
    live_pct: float | None,
    local_weekly_usd: float,
    baseline_limit_usd: float,
    is_live: bool,
) -> tuple[float, bool, bool]:
    """Calibrate weekly cap from live quota while refusing to shrink below plan baseline.

    When ``local_weekly_usd << live_pct * baseline``, a naive
    ``local_weekly_usd / (live_pct / 100)`` collapses the implied weekly cap
    because external (laptop / web / phone) usage consumed part of the quota.
    This guard keeps ``baseline_limit_usd`` as a strict floor so multi-device
    usage never shrinks the weekly ceiling.

    Returns ``(weekly_limit_usd, is_calibrated, floor_guarded)``.
    """
    baseline = round(max(1.0, float(baseline_limit_usd)), 2)
    if not is_live or live_pct is None:
        return baseline, False, False
    try:
        pct = float(live_pct)
        wk_usd = max(0.0, float(local_weekly_usd or 0.0))
    except (TypeError, ValueError):
        return baseline, False, False
    if not math.isfinite(pct) or pct < 5.0:
        return baseline, False, False
    if wk_usd <= 0.0:
        # Live quota is >=5% with $0 local spend: clearly external usage, keep baseline.
        return baseline, False, True

    implied = wk_usd / (pct / 100.0)
    if not math.isfinite(implied) or implied < 15.0:
        return baseline, False, True

    # Never shrink the implied weekly ceiling below the plan baseline.
    if implied + 0.01 < baseline:
        return baseline, False, True

    return round(implied, 2), True, False


def compute_other_device_usage(
    platform: str,
    *,
    live_pct: float | None,
    local_weekly_usd: float,
    weekly_limit_usd: float,
    is_live: bool,
    floor_guarded: bool = False,
) -> dict[str, Any]:
    """Estimate share of live quota consumed on other devices / web chat."""
    empty = {
        "other_device_share_pct": 0.0,
        "other_device_pct_points": 0.0,
        "local_expected_pct": 0.0,
        "other_device_note": "",
        "non_trivial": False,
    }
    if not is_live or live_pct is None:
        return empty
    try:
        pct = float(live_pct)
        wk_usd = max(0.0, float(local_weekly_usd or 0.0))
        lim_usd = float(weekly_limit_usd or 0.0)
    except (TypeError, ValueError):
        return empty
    if not math.isfinite(pct) or pct < 1.0 or lim_usd <= 0.0:
        return empty

    local_expected_pct = min(pct, (wk_usd / lim_usd) * 100.0)
    unaccounted_pts = max(0.0, pct - local_expected_pct)
    share_pct = round(max(0.0, min(100.0, (unaccounted_pts / pct) * 100.0)), 1)
    unaccounted_pts_r = round(unaccounted_pts, 1)
    local_expected_r = round(local_expected_pct, 1)

    non_trivial = bool(share_pct > OTHER_DEVICE_THRESHOLD_PCT and unaccounted_pts >= 1.0)
    note = ""
    if non_trivial:
        plat_label = {
            "claude": "Claude",
            "antigravity": "Antigravity",
            "codex": "Codex",
        }.get(str(platform or "").strip().lower(), str(platform or "Provider"))
        floor_bit = (
            f" Weekly cap floor kept at ${lim_usd:.0f}."
            if floor_guarded
            else ""
        )
        note = (
            f"~{share_pct:.0f}% of {plat_label} live quota (~{unaccounted_pts_r:.1f} pts of {pct:.1f}%) "
            f"is from other devices / web chat.{floor_bit}"
        )
    return {
        "other_device_share_pct": share_pct,
        "other_device_pct_points": unaccounted_pts_r,
        "local_expected_pct": local_expected_r,
        "other_device_note": note,
        "non_trivial": non_trivial,
    }


def summarize_other_device_usage(cloud_usage: dict[str, Any] | None) -> dict[str, Any]:
    """Summarize multi-device usage across platforms for the ``/api/usage`` payload."""
    cu = cloud_usage if isinstance(cloud_usage, dict) else {}
    by_plat: dict[str, dict[str, Any]] = {}
    best_share = 0.0
    best_note = ""
    best_plat = None

    for plat in SUPPORTED_PROVIDERS:
        row = cu.get(plat)
        if not isinstance(row, dict):
            continue
        share = float(row.get("other_device_share_pct") or 0.0)
        pts = float(row.get("other_device_pct_points") or 0.0)
        note = str(row.get("other_device_note") or "")
        by_plat[plat] = {
            "other_device_share_pct": round(share, 1),
            "other_device_pct_points": round(pts, 1),
            "other_device_note": note,
            "live_pct": row.get("total_weekly_pct") if row.get("is_live") else None,
            "local_weekly_usd": row.get("weekly_usd"),
            "weekly_limit_usd": row.get("weekly_limit_usd"),
            "weekly_limit_floor_guarded": bool(row.get("weekly_limit_floor_guarded")),
            "burn_rate_source": row.get("burn_rate_source"),
            "burn_rate_pct_per_day": row.get("burn_rate_pct_per_day"),
        }
        if share > best_share and note:
            best_share = share
            best_note = note
            best_plat = plat

    return {
        "other_device_share_pct": round(best_share, 1),
        "other_device_note": best_note,
        "other_device_platform": best_plat,
        "other_device_by_platform": by_plat,
    }
