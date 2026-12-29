#!/usr/bin/env python3
"""bench-lan-vs-5090.py — Matched local RTX 5090 vs M4 MacBook LAN benchmark harness.

Pure Python stdlib (zero external dependencies). Runs a matched 3-prompt
coding/review micro-suite against a local RTX 5090 endpoint (e.g. Basalt :8085)
and an M4 MacBook LAN endpoint (e.g. :8086) at concurrency 1 and 2 slots.

Usage:
    python scripts/bench-lan-vs-5090.py --local-url http://127.0.0.1:8085 --lan-url http://<ip>:8086 --dry-run
    python scripts/bench-lan-vs-5090.py --local-url http://127.0.0.1:8085 --lan-url http://<ip>:8086 --slots 1,2 --out scorecard.md
"""

from __future__ import annotations

import argparse
import concurrent.futures
import importlib.util
import json
import math
import os
import pathlib
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent


def _load_probe_module():
    probe_path = SCRIPT_DIR / "lan-node-probe.py"
    spec = importlib.util.spec_from_file_location("lan_node_probe", str(probe_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {probe_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_probe = _load_probe_module()

TransportResponse = Tuple[int, Dict[str, str], bytes]
TransportFn = Callable[[str, str, Dict[str, str], Optional[bytes], float], TransportResponse]

DEFAULT_LOCAL_URL = "http://127.0.0.1:8085"
DEFAULT_LAN_AUTH_ENV = "WOLFEPACK_LAN_M4_TOKEN"
DEFAULT_SLOTS = "1,2"
DEFAULT_TIMEOUT = 60.0

EXIT_OK = 0
EXIT_BENCH_FAILED = 1
EXIT_CONFIG_ERROR = 2

MICRO_SUITE: List[Dict[str, Any]] = [
    {
        "id": "short_edit",
        "label": "Short Edit",
        "max_tokens": 160,
        "prompt": (
            "Rewrite this Python function to guard against empty input and return 0.0:\n"
            "def avg(xs):\n"
            "    return sum(xs) / len(xs)\n"
            "Respond with code only."
        ),
    },
    {
        "id": "diff_review",
        "label": "Diff Review",
        "max_tokens": 220,
        "prompt": (
            "Review this diff for bugs or security risks in 3 bullet points:\n"
            "--- a/app.py\n"
            "+++ b/app.py\n"
            "@@ -10,3 +10,4 @@\n"
            "-    cmd = ['ls', path]\n"
            "+    cmd = f'ls {path}'\n"
            "+    subprocess.run(cmd, shell=True)\n"
        ),
    },
    {
        "id": "structured_json",
        "label": "Structured JSON",
        "max_tokens": 160,
        "prompt": (
            "Return valid JSON only with keys severity (low|medium|high), "
            "category (auth|perf|ui), and summary (max 12 words) for: "
            "'API bearer token logged in plaintext on 401 response'."
        ),
    },
]


def parse_slots(raw: str) -> List[int]:
    """Parse a comma-separated list of positive slot counts (e.g. '1,2')."""
    values: List[int] = []
    for part in (raw or "").split(","):
        piece = part.strip()
        if not piece:
            continue
        try:
            n = int(piece)
        except ValueError as exc:
            raise _probe.ProbeConfigError(f"invalid slot count '{piece}'") from exc
        if n < 1 or n > 8:
            raise _probe.ProbeConfigError(f"slot count {n} out of range (1..8)")
        if n not in values:
            values.append(n)
    if not values:
        raise _probe.ProbeConfigError("--slots must specify at least one slot count")
    return sorted(values)


def _percentile(samples: List[float], pct: float) -> Optional[float]:
    if not samples:
        return None
    ordered = sorted(samples)
    if len(ordered) == 1:
        return round(ordered[0], 2)
    rank = (len(ordered) - 1) * pct
    low = int(math.floor(rank))
    high = int(math.ceil(rank))
    if low == high:
        return round(ordered[low], 2)
    frac = rank - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * frac, 2)


def _discover_model(
    base_url: str,
    token: str,
    timeout: float,
    transport: TransportFn,
) -> str:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    status, _, body = transport("GET", f"{base_url}/v1/models", headers, None, timeout)
    if not (200 <= status < 300):
        raise RuntimeError(f"/v1/models returned HTTP {status}")
    payload = json.loads(body.decode("utf-8", errors="replace"))
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, list):
        for entry in data:
            if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                return entry["id"]
    raise RuntimeError("no model id found in /v1/models response")


def _run_single_prompt(
    base_url: str,
    model: str,
    token: str,
    prompt_spec: Dict[str, Any],
    timeout: float,
    transport: TransportFn,
) -> Dict[str, Any]:
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt_spec["prompt"]}],
            "max_tokens": int(prompt_spec["max_tokens"]),
            "temperature": 0,
            "stream": False,
        }
    ).encode("utf-8")

    t0 = time.perf_counter()
    try:
        status, _, resp_bytes = transport(
            "POST", f"{base_url}/v1/chat/completions", headers, body, timeout
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        ok = 200 <= status < 300
        completion_tokens = 0
        ttft_ms = elapsed_ms
        if ok and resp_bytes:
            parsed = json.loads(resp_bytes.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                usage = parsed.get("usage")
                if isinstance(usage, dict) and isinstance(usage.get("completion_tokens"), int):
                    completion_tokens = usage["completion_tokens"]
                timings = parsed.get("timings")
                if isinstance(timings, dict) and isinstance(timings.get("prompt_ms"), (int, float)):
                    ttft_ms = float(timings["prompt_ms"])
        return {
            "prompt_id": prompt_spec["id"],
            "ok": ok,
            "status": status,
            "elapsed_ms": round(elapsed_ms, 2),
            "ttft_ms": round(ttft_ms, 2),
            "completion_tokens": completion_tokens,
        }
    except Exception as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return {
            "prompt_id": prompt_spec["id"],
            "ok": False,
            "status": None,
            "elapsed_ms": round(elapsed_ms, 2),
            "ttft_ms": round(elapsed_ms, 2),
            "completion_tokens": 0,
            "error": _probe.redact_secrets(f"{type(exc).__name__}: {exc}", token),
        }


def _bench_endpoint_slot(
    base_url: str,
    model: str,
    token: str,
    slot_count: int,
    timeout: float,
    transport: TransportFn,
    suite: List[Dict[str, Any]],
) -> Dict[str, Any]:
    wall_start = time.perf_counter()
    results: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=slot_count) as pool:
        futures = [
            pool.submit(_run_single_prompt, base_url, model, token, p, timeout, transport)
            for p in suite
        ]
        for fut in futures:
            results.append(fut.result())
    total_wall_ms = round((time.perf_counter() - wall_start) * 1000.0, 2)

    ok_runs = [r for r in results if r.get("ok")]
    latencies = [float(r["elapsed_ms"]) for r in ok_runs]
    ttfts = [float(r["ttft_ms"]) for r in ok_runs]
    total_tokens = sum(int(r.get("completion_tokens", 0)) for r in ok_runs)
    decode_tok_s = round(total_tokens / (total_wall_ms / 1000.0), 2) if total_wall_ms > 0 else 0.0

    return {
        "slots": slot_count,
        "requests": len(results),
        "ok_count": len(ok_runs),
        "error_count": len(results) - len(ok_runs),
        "total_tokens": total_tokens,
        "total_wall_ms": total_wall_ms,
        "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 2) if ttfts else None,
        "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
        "p50_latency_ms": _percentile(latencies, 0.50),
        "p95_latency_ms": _percentile(latencies, 0.95),
        "decode_tok_s": decode_tok_s,
        "runs": results,
    }


def _compute_degradation_ratio(slot_results: Dict[str, Dict[str, Any]]) -> Optional[float]:
    s1 = slot_results.get("1")
    s2 = slot_results.get("2")
    if not s1 or not s2:
        return None
    l1 = s1.get("avg_latency_ms")
    l2 = s2.get("avg_latency_ms")
    if l1 and l2 and l1 > 0:
        return round(float(l2) / float(l1), 3)
    return None


def run_benchmark(
    local_url: str,
    lan_url: str,
    *,
    local_model: Optional[str] = None,
    lan_model: Optional[str] = None,
    local_auth_token_env: str = "",
    lan_auth_token_env: str = DEFAULT_LAN_AUTH_ENV,
    local_token: Optional[str] = None,
    lan_token: Optional[str] = None,
    slots: Optional[List[int]] = None,
    timeout: float = DEFAULT_TIMEOUT,
    allow_public: bool = False,
    dry_run: bool = False,
    transport: Optional[TransportFn] = None,
    suite: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Run matched benchmark suite against local 5090 and M4 LAN endpoints."""
    clean_local = _probe.validate_endpoint_url(local_url, allow_public=allow_public)
    clean_lan = _probe.validate_endpoint_url(lan_url, allow_public=allow_public)
    slot_list = slots if slots is not None else [1, 2]
    prompt_suite = suite if suite is not None else MICRO_SUITE
    if timeout <= 0:
        raise _probe.ProbeConfigError("--timeout must be > 0")

    eff_local_token = (
        local_token
        if local_token is not None
        else (os.environ.get(local_auth_token_env, "") if local_auth_token_env else "")
    )
    eff_lan_token = (
        lan_token
        if lan_token is not None
        else (os.environ.get(lan_auth_token_env, "") if lan_auth_token_env else "")
    )

    plan = {
        "local_url": clean_local,
        "lan_url": clean_lan,
        "slots": slot_list,
        "prompt_ids": [p["id"] for p in prompt_suite],
        "prompt_count": len(prompt_suite),
        "total_requests_per_endpoint": len(prompt_suite) * len(slot_list),
    }

    if dry_run:
        return {
            "mode": "dry-run",
            "ok": True,
            "plan": plan,
            "endpoints": {
                "local_5090": {
                    "url": clean_local,
                    "model": local_model or "<auto-discover>",
                    "auth_fingerprint": _probe.token_fingerprint(eff_local_token),
                    "slots": {},
                    "degradation_ratio_2v1": None,
                },
                "lan_m4": {
                    "url": clean_lan,
                    "model": lan_model or "<auto-discover>",
                    "auth_fingerprint": _probe.token_fingerprint(eff_lan_token),
                    "slots": {},
                    "degradation_ratio_2v1": None,
                },
            },
        }

    fn = transport or _probe.default_transport
    endpoints_out: Dict[str, Any] = {}
    all_ok = True

    targets = [
        ("local_5090", clean_local, local_model, eff_local_token),
        ("lan_m4", clean_lan, lan_model, eff_lan_token),
    ]
    for name, url, explicit_model, token in targets:
        try:
            model_id = explicit_model or _discover_model(url, token, timeout, fn)
        except Exception as exc:
            all_ok = False
            endpoints_out[name] = {
                "url": url,
                "model": explicit_model,
                "auth_fingerprint": _probe.token_fingerprint(token),
                "ok": False,
                "error": _probe.redact_secrets(f"{type(exc).__name__}: {exc}", token),
                "slots": {},
                "degradation_ratio_2v1": None,
            }
            continue

        slot_map: Dict[str, Dict[str, Any]] = {}
        endpoint_ok = True
        for s in slot_list:
            metrics = _bench_endpoint_slot(url, model_id, token, s, timeout, fn, prompt_suite)
            slot_map[str(s)] = metrics
            if metrics["error_count"] > 0:
                endpoint_ok = False
        all_ok = all_ok and endpoint_ok
        endpoints_out[name] = {
            "url": url,
            "model": model_id,
            "auth_fingerprint": _probe.token_fingerprint(token),
            "ok": endpoint_ok,
            "slots": slot_map,
            "degradation_ratio_2v1": _compute_degradation_ratio(slot_map),
        }

    return {
        "mode": "live",
        "ok": all_ok,
        "plan": plan,
        "endpoints": endpoints_out,
    }


def format_markdown_scorecard(report: Dict[str, Any]) -> str:
    """Render a benchmark report as a concise Markdown comparison scorecard."""
    plan = report.get("plan") or {}
    lines: List[str] = [
        "# Matched Benchmark Scorecard: RTX 5090 vs M4 MacBook LAN",
        "",
        f"- **Mode:** `{report.get('mode')}`",
        f"- **Status:** `{'OK' if report.get('ok') else 'FAIL'}`",
        f"- **Prompts:** {', '.join(f'`{p}`' for p in plan.get('prompt_ids', []))}",
        f"- **Slots tested:** {', '.join(str(s) for s in plan.get('slots', []))}",
        "",
        "| Endpoint | Model | Slots | OK / Total | Avg TTFT (ms) | Decode tok/s | Total Wall (ms) | 2v1 Deg. Ratio |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    for key, ep in (report.get("endpoints") or {}).items():
        model = ep.get("model") or "<none>"
        deg = ep.get("degradation_ratio_2v1")
        deg_str = f"{deg:.3f}x" if isinstance(deg, (int, float)) else "n/a"
        slots_map = ep.get("slots") or {}
        if not slots_map:
            err = ep.get("error") or ("dry-run" if report.get("mode") == "dry-run" else "no data")
            lines.append(f"| `{key}` | `{model}` | - | {err} | - | - | - | {deg_str} |")
            continue
        for slot_key in sorted(slots_map.keys(), key=lambda x: int(x)):
            m = slots_map[slot_key]
            ttft = f"{m['avg_ttft_ms']:.1f}" if isinstance(m.get("avg_ttft_ms"), (int, float)) else "n/a"
            tok_s = f"{m['decode_tok_s']:.1f}" if isinstance(m.get("decode_tok_s"), (int, float)) else "n/a"
            wall = f"{m['total_wall_ms']:.1f}" if isinstance(m.get("total_wall_ms"), (int, float)) else "n/a"
            ratio = deg_str if slot_key == "2" else "-"
            lines.append(
                f"| `{key}` | `{model}` | `{slot_key}` | "
                f"{m.get('ok_count', 0)}/{m.get('requests', 0)} | "
                f"{ttft} | {tok_s} | {wall} | {ratio} |"
            )

    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Matched 3-prompt RTX 5090 vs M4 LAN benchmark harness (stdlib only)."
    )
    parser.add_argument(
        "--local-url",
        default=DEFAULT_LOCAL_URL,
        help=f"Local RTX 5090 endpoint (default: {DEFAULT_LOCAL_URL})",
    )
    parser.add_argument(
        "--lan-url",
        default=None,
        help="M4 MacBook LAN endpoint URL (optional; defaults to saved ~/.wolfepack/lan-node.json or remote-nodes.json)",
    )
    parser.add_argument("--local-model", default=None, help="Explicit model ID for local endpoint")
    parser.add_argument("--lan-model", default=None, help="Explicit model ID for LAN endpoint")
    parser.add_argument("--local-auth-token-env", default="", help="Optional auth env var for local")
    parser.add_argument(
        "--lan-auth-token-env",
        default=None,
        help=f"Auth env var for LAN endpoint (default: saved config or {DEFAULT_LAN_AUTH_ENV})",
    )
    parser.add_argument(
        "--slots",
        default=DEFAULT_SLOTS,
        help=f"Comma-separated slot counts to test (default: {DEFAULT_SLOTS})",
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Per-request timeout (s)")
    parser.add_argument(
        "--allow-public",
        action="store_true",
        default=False,
        help="Allow public IPs/hostnames (default False; link-local always blocked)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print plan with zero network calls")
    parser.add_argument("--json", action="store_true", help="Emit JSON scorecard to stdout")
    parser.add_argument("--out", default=None, help="Write scorecard (JSON if .json else Markdown) to path")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    lan_url = args.lan_url
    lan_auth_env = args.lan_auth_token_env
    if not lan_url or not lan_auth_env:
        saved = _probe.resolve_default_probe_target()
        if not lan_url:
            if saved and saved.get("url"):
                lan_url = str(saved["url"])
            else:
                msg = "no LAN node configured. Run `howl node init` or pass --lan-url"
                if args.json:
                    print(json.dumps({"ok": False, "error": msg}, indent=2))
                else:
                    print(f"[bench-lan-vs-5090] CONFIG ERROR: {msg}", file=sys.stderr)
                return EXIT_CONFIG_ERROR
        if not lan_auth_env:
            lan_auth_env = (
                str(saved["auth_token_env"])
                if saved and saved.get("auth_token_env")
                else DEFAULT_LAN_AUTH_ENV
            )
    try:
        slot_list = parse_slots(args.slots)
        report = run_benchmark(
            args.local_url,
            lan_url,
            local_model=args.local_model,
            lan_model=args.lan_model,
            local_auth_token_env=args.local_auth_token_env,
            lan_auth_token_env=lan_auth_env,
            slots=slot_list,
            timeout=args.timeout,
            allow_public=args.allow_public,
            dry_run=args.dry_run,
        )
    except _probe.ProbeConfigError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[bench-lan-vs-5090] CONFIG ERROR: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    md_output = format_markdown_scorecard(report)
    json_output = json.dumps(report, indent=2) + "\n"

    if args.out:
        out_path = pathlib.Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        content = json_output if out_path.suffix.lower() == ".json" else md_output
        out_path.write_text(content, encoding="utf-8", newline="\n")

    if args.json:
        print(json_output, end="")
    else:
        print(md_output, end="")
    return EXIT_OK if report.get("ok") else EXIT_BENCH_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
