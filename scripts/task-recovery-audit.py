#!/usr/bin/env python3
"""Zero-Drop Task Recovery audit CLI (wp-ynv.3).

Inspects and/or triggers the built-in 15-minute zero-token Task Recovery
watchdog implemented by ``packages/wolfeden/task_recovery.py``:

* default (``status``) mode reads the drops ledger / summary / config and
  prints a scannable audit report;
* ``--scan`` runs one **dry-run** recovery sweep first (zero disk writes,
  zero LLM tokens) and reports the delta;
* ``--live`` runs a **real** recovery sweep first (persists the ledger and
  summary, may auto-file ``[Auto-Recovered]`` Beads);
* ``--url BASE`` queries a running WolfeDen server
  (``GET /api/task-recovery/status``, ``POST /api/task-recovery/scan``)
  through ``urllib.request`` instead of reading local files.

Local-mode paths resolve as: explicit flag > ``WOLFEPACK_TASK_*`` env var >
``~/.wolfepack`` default (see ``task_recovery.resolve_*_path``), so hermetic
runs only need temp paths via flags or env vars.

Stdlib only. Exit codes: ``0`` success, ``2`` invalid arguments (argparse),
``1`` runtime/HTTP errors (a ``{"ok": false, "error": ...}`` JSON object is
printed to stdout when ``--json`` is set).
"""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

import task_recovery as tr  # noqa: E402

DEFAULT_LIMIT = 25
MIN_LIMIT = 1
MAX_LIMIT = 500
MIN_AGE_MINUTES = 0.0
MAX_AGE_MINUTES = 1440.0
HTTP_STATUS_TIMEOUT = 15.0
HTTP_SCAN_TIMEOUT = 60.0

MODE_STATUS = "status"
MODE_DRY_RUN_SCAN = "dry_run_scan"
MODE_LIVE_SCAN = "live_scan"

MODE_LABELS = {
    MODE_STATUS: "Status",
    MODE_DRY_RUN_SCAN: "Dry-Run Scan",
    MODE_LIVE_SCAN: "Live Scan",
}

KPI_KEYS = (
    "dropped_24h",
    "recovery_rate_pct",
    "zero_drop_streak_hours",
    "active_at_risk_count",
    "unrecovered",
    "recovered_auto",
    "dropped_total",
)


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="task-recovery-audit.py",
        description=(
            "Audit the Zero-Drop Task Recovery watchdog: report drop health, "
            "optionally run a dry-run or live recovery sweep first."
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit a single clean JSON object on stdout instead of the human report",
    )
    parser.add_argument(
        "--scan",
        action="store_true",
        help="run a recovery scan before reporting (dry-run unless --live is also passed)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="run a LIVE recovery scan (dry_run=False; implies --scan)",
    )
    parser.add_argument(
        "--yes",
        "-y",
        action="store_true",
        help=(
            "confirm writing to the default ~/.wolfepack ledger in local --live mode "
            "(when no path override or --url is set)"
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"max recent drop rows to include (default {DEFAULT_LIMIT}, clamped {MIN_LIMIT}..{MAX_LIMIT})",
    )
    parser.add_argument(
        "--project",
        default="",
        help="filter displayed drops / scope the scan to one project (slug or id)",
    )
    parser.add_argument(
        "--min-age-minutes",
        type=float,
        default=None,
        help=f"override min_drop_age_minutes for --scan/--live ({MIN_AGE_MINUTES}..{MAX_AGE_MINUTES})",
    )
    parser.add_argument(
        "--url",
        default="",
        help="query a running WolfeDen server (e.g. http://127.0.0.1:4100) instead of local files",
    )
    parser.add_argument("--ledger", default=None, help="explicit drops-ledger path (local mode)")
    parser.add_argument("--summary", default=None, help="explicit drops-summary path (local mode)")
    parser.add_argument("--config", default=None, help="explicit recovery-config path (local mode)")
    parser.add_argument("--intake", default=None, help="explicit intake path (local mode)")
    return parser


def _resolve_mode(args: argparse.Namespace) -> tuple[str, bool]:
    """Return ``(mode, dry_run)``; ``--live`` implies a scan with ``dry_run=False``."""
    if args.live:
        return MODE_LIVE_SCAN, False
    if args.scan:
        return MODE_DRY_RUN_SCAN, True
    return MODE_STATUS, True


def _default_local_live_targets(args: argparse.Namespace) -> list[tuple[str, pathlib.Path]]:
    """Return any resolved write targets that still point at the shared ~/.wolfepack defaults."""
    candidates = (
        ("ledger", tr.resolve_drops_ledger_path(args.ledger), tr.DEFAULT_DROPS_LEDGER_PATH),
        ("summary", tr.resolve_drops_summary_path(args.summary), tr.DEFAULT_DROPS_SUMMARY_PATH),
        ("intake", tr.resolve_intake_path(args.intake), tr.DEFAULT_INTAKE_PATH),
    )
    hits: list[tuple[str, pathlib.Path]] = []
    for label, resolved, default_path in candidates:
        try:
            same = resolved.resolve() == default_path.resolve()
        except OSError:
            same = resolved == default_path
        if same:
            hits.append((label, resolved))
    return hits


def _validate(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    args.limit = max(MIN_LIMIT, min(MAX_LIMIT, int(args.limit)))
    if args.min_age_minutes is not None:
        value = float(args.min_age_minutes)
        if not math.isfinite(value) or value < MIN_AGE_MINUTES or value > MAX_AGE_MINUTES:
            parser.error(
                f"--min-age-minutes must be a finite number between "
                f"{MIN_AGE_MINUTES} and {MAX_AGE_MINUTES}"
            )
    if args.url:
        raw_url = args.url.strip()
        if not raw_url:
            parser.error("--url must not be empty")
        parsed = urllib.parse.urlsplit(raw_url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            parser.error("--url must be an http:// or https:// URL with a host")
        if parsed.query or parsed.fragment or "?" in raw_url or "#" in raw_url:
            parser.error("--url must not contain query parameters (?) or fragments (#)")
        args.url = raw_url.rstrip("/")
    elif args.live and not args.yes:
        default_hits = _default_local_live_targets(args)
        if default_hits:
            paths_desc = ", ".join(f"{label}={path}" for label, path in default_hits)
            parser.error(
                f"--live in local mode would write the shared default watchdog path(s) "
                f"({paths_desc}), which are not cross-process locked against a running "
                "WolfeDen server. Pass --yes to confirm local writes, use "
                "--url http://127.0.0.1:4100 --live to scan through the server, or override "
                "paths via --ledger/--summary/--intake / WOLFEPACK_TASK_* env vars."
            )
    return 0


# ---------------------------------------------------------------------------
# Data collection: local (in-process) or remote (HTTP)
# ---------------------------------------------------------------------------


def _http_get_json(url: str, timeout: float = HTTP_STATUS_TIMEOUT) -> dict:
    request = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", errors="replace")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise RuntimeError(f"{url} returned a non-object JSON body")
    return payload


def _http_post_json(url: str, payload_body: dict, timeout: float = HTTP_SCAN_TIMEOUT) -> dict:
    body = json.dumps(payload_body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=body, method="POST", headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8", errors="replace")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise RuntimeError(f"{url} returned a non-object JSON body")
    return payload


def _http_error_text(exc: urllib.error.HTTPError) -> str:
    detail = ""
    try:
        raw = exc.read().decode("utf-8", errors="replace")
        payload = json.loads(raw)
        if isinstance(payload, dict):
            detail = str(payload.get("error") or "").strip()
    except Exception:
        detail = ""
    suffix = f": {detail}" if detail else ""
    return f"HTTP {exc.code} from {exc.url}{suffix}"


def _collect_local(args: argparse.Namespace, mode: str, dry_run: bool) -> tuple[dict, dict | None]:
    """Run the optional sweep in-process, then read the status snapshot."""
    service = tr.TaskRecoveryService(
        intake_path=args.intake,
        drops_ledger_path=args.ledger,
        drops_summary_path=args.summary,
        config_path=args.config,
    )
    scan_result: dict | None = None
    if mode != MODE_STATUS:
        scan_result = service.run_scan(
            dry_run=dry_run,
            trigger="manual",
            project_id=str(args.project or "").strip() or None,
            min_age_minutes=args.min_age_minutes,
        )
        if not isinstance(scan_result, dict) or not scan_result.get("ok"):
            raise RuntimeError(
                f"local scan failed: {(scan_result or {}).get('error') or 'no result'}"
            )
    status = service.get_status(limit=args.limit)
    if not isinstance(status, dict) or not status.get("ok"):
        raise RuntimeError("local status read failed")
    return status, scan_result


def _collect_remote(args: argparse.Namespace, mode: str, dry_run: bool) -> tuple[dict, dict | None]:
    """Run the optional sweep over HTTP, then read the status snapshot."""
    base = args.url
    scan_result: dict | None = None
    if mode != MODE_STATUS:
        scan_body: dict = {"dry_run": dry_run, "trigger": "manual"}
        project = str(args.project or "").strip()
        if project:
            scan_body["project_id"] = project
        if args.min_age_minutes is not None:
            scan_body["min_age_minutes"] = float(args.min_age_minutes)
        scan_result = _http_post_json(f"{base}/api/task-recovery/scan", scan_body)
        if not scan_result.get("ok"):
            raise RuntimeError(f"remote scan failed: {scan_result.get('error') or 'unknown error'}")
    status = _http_get_json(f"{base}/api/task-recovery/status?limit={args.limit}")
    if not status.get("ok"):
        raise RuntimeError(f"remote status failed: {status.get('error') or 'unknown error'}")
    return status, scan_result


def _collect(args: argparse.Namespace, mode: str, dry_run: bool) -> tuple[dict, dict | None]:
    if args.url:
        return _collect_remote(args, mode, dry_run)
    return _collect_local(args, mode, dry_run)


# ---------------------------------------------------------------------------
# Output shaping
# ---------------------------------------------------------------------------


def _row_matches_project(row: dict, wanted: str) -> bool:
    if not wanted:
        return True
    project_id = str(row.get("project_id") or "")
    slug = str(row.get("project_slug") or "").strip().lower()
    needle = wanted.strip()
    if not needle:
        return True
    return (
        project_id == needle
        or slug == needle.lower()
        or project_id.strip().lower() == needle.lower()
    )


def _filter_rows(rows: list, wanted: str) -> list:
    if not isinstance(rows, list):
        return []
    if not wanted:
        return [row for row in rows if isinstance(row, dict)]
    return [row for row in rows if isinstance(row, dict) and _row_matches_project(row, wanted)]


def _scan_summary_text(scan_result: dict | None) -> str:
    """The watchdog's own one-line digest (``_format_scan_summary``), best effort."""
    if not scan_result:
        return ""
    formatter = getattr(tr, "_format_scan_summary", None)
    if not callable(formatter):
        return ""
    try:
        return str(formatter(scan_result)).strip()
    except Exception:
        return ""


def _build_payload(
    args: argparse.Namespace,
    mode: str,
    status: dict,
    scan_result: dict | None,
) -> dict:
    summary = status.get("summary") if isinstance(status.get("summary"), dict) else {}
    config = status.get("config") if isinstance(status.get("config"), dict) else {}
    project = str(args.project or "").strip()
    recent = _filter_rows(status.get("recent_drops"), project)
    open_drops = _filter_rows(status.get("open_drops"), project)
    payload: dict = {
        "ok": True,
        "mode": mode,
        "summary": summary,
        "config": config,
        "recent_drops": recent,
        "open_drops": open_drops,
        "shift_attribution": summary.get("shift_attribution") or [],
    }
    if args.url:
        payload["url"] = args.url
    if scan_result is not None:
        payload["scan"] = scan_result
    return payload


def _fmt_row_line(row: dict) -> str:
    status = str(row.get("status") or "-")
    drop_id = str(row.get("id") or "-")
    cause = str(row.get("drop_cause") or "-")
    slug = str(row.get("project_slug") or "").strip() or str(row.get("project_id") or "-")
    shift = row.get("source_shift")
    shift_label = f"shift {shift}" if shift not in (None, "") else "shift -"
    bead = str(row.get("recovered_bead_id") or "").strip() or "-"
    detected = str(row.get("detected_at") or "-")
    text = str(row.get("summary") or "").strip().replace("\n", " ")
    if len(text) > 120:
        text = text[:117] + "..."
    mode = str(row.get("recovery_mode") or "").strip()
    mode_suffix = f" [{mode}]" if mode else ""
    return (
        f"  - [{status}{mode_suffix}] {drop_id} | {cause} | {slug} | {shift_label} "
        f"| bead {bead} | detected {detected}\n    {text or '(no summary)'}"
    )


def _fmt_shift_bucket(bucket: dict) -> str:
    shift = bucket.get("shift")
    label = f"shift {shift}" if shift is not None else "unassigned"
    threads = bucket.get("thread_ids") or []
    thread_note = f" threads={', '.join(str(t) for t in threads)}" if threads else ""
    return (
        f"  - {label}: dropped={bucket.get('dropped', 0)} "
        f"recovered={bucket.get('recovered', 0)} "
        f"unrecovered={bucket.get('unrecovered', 0)} "
        f"auto_recovered={bucket.get('auto_recovered', 0)}{thread_note}"
    )


def _format_human(payload: dict, args: argparse.Namespace) -> str:
    mode = payload["mode"]
    summary = payload["summary"]
    config = payload["config"]
    scan_result = payload.get("scan")
    lines: list[str] = []

    lines.append(f"Zero-Drop Task Recovery Audit - {MODE_LABELS.get(mode, mode)}")
    lines.append("-" * 60)
    lines.append(
        "watchdog: "
        f"enabled={config.get('enabled')} "
        f"interval_minutes={config.get('interval_minutes')} "
        f"cron='{config.get('cron') or '-'}'"
    )
    lines.append(f"last_scan_at: {summary.get('last_scan_at') or '-'}")
    if args.url:
        lines.append(f"source: {args.url}")
    lines.append("")

    kpi_parts = [f"{key}={summary.get(key)}" for key in KPI_KEYS]
    lines.append("KPIs: " + "  ".join(kpi_parts))
    lines.append("")

    if scan_result is not None:
        lines.append(
            "scan delta: "
            f"newly_detected={len(scan_result.get('newly_detected') or [])}  "
            f"reconciled={len(scan_result.get('reconciled') or [])}  "
            f"auto_filed={len(scan_result.get('auto_filed') or [])}  "
            f"resurfaced_cards={len(scan_result.get('resurfaced_cards') or [])}  "
            f"llm_tokens_used={scan_result.get('llm_tokens_used', 0)}"
        )
        digest = _scan_summary_text(scan_result)
        if digest:
            lines.append(digest)
        lines.append("")

    attribution = payload.get("shift_attribution") or []
    if attribution:
        lines.append(f"Shift attribution ({len(attribution)} bucket(s)):")
        for bucket in attribution:
            if isinstance(bucket, dict):
                lines.append(_fmt_shift_bucket(bucket))
        lines.append("")

    recent = payload.get("recent_drops") or []
    project = str(args.project or "").strip()
    scope = f", project filter: {project}" if project else ""
    lines.append(f"Recent drops (showing {len(recent)}{scope}):")
    if recent:
        for row in recent:
            lines.append(_fmt_row_line(row))
    else:
        lines.append("  (none)")

    open_drops = payload.get("open_drops") or []
    lines.append("")
    lines.append(f"Open drops: {len(open_drops)}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    _validate(args, parser)
    mode, dry_run = _resolve_mode(args)

    try:
        status, scan_result = _collect(args, mode, dry_run)
        payload = _build_payload(args, mode, status, scan_result)
    except urllib.error.HTTPError as exc:
        return _emit_error(_http_error_text(exc), args.json)
    except Exception as exc:  # noqa: BLE001 - CLI boundary: report, never traceback
        return _emit_error(f"{type(exc).__name__}: {exc}", args.json)

    if args.json:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        sys.stdout.write(_format_human(payload, args) + "\n")
    return 0


def _emit_error(message: str, as_json: bool) -> int:
    """Exit ``1`` with a clean message (JSON object when ``--json`` is set)."""
    if as_json:
        json.dump({"ok": False, "error": message}, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        print(f"task-recovery-audit: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())