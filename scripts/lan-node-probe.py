#!/usr/bin/env python3
"""lan-node-probe.py — SSRF-safe LAN / Tailscale inference node probe CLI.

Pure Python stdlib (zero external dependencies). Probes an OpenAI-compatible
endpoint (and optional Anthropic /v1/messages surface) for an M4 MacBook LAN
compute node or local RTX 5090 Basalt node without ever printing raw tokens.

Usage:
    python scripts/lan-node-probe.py --url http://<ip>:8086 --dry-run
    python scripts/lan-node-probe.py --url http://<ip>:8086 --check-anthropic --json
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import ipaddress
import json
import os
import pathlib
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
STRICT_IPV4_RE = re.compile(
    r"^(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})$"
)
NUMERIC_OR_HEX_HOST_RE = re.compile(
    r"^(?:0[xX][0-9a-fA-F]+|\d+)(?:\.(?:0[xX][0-9a-fA-F]+|\d+))*$"
)


def _load_lan_node_helper():
    path = SCRIPT_DIR / "lan-node.py"
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location("lan_node_probe_cfg_helper", str(path))
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def resolve_default_probe_target() -> Optional[Dict[str, Any]]:
    """Auto-load saved endpoint from ~/.wolfepack/lan-node.json or remote-nodes.json."""
    helper = _load_lan_node_helper()
    if helper is None:
        return None
    try:
        return helper.resolve_saved_endpoint()
    except Exception:
        return None

TransportResponse = Tuple[int, Dict[str, str], bytes]
TransportFn = Callable[[str, str, Dict[str, str], Optional[bytes], float], TransportResponse]

TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
LINK_LOCAL_V4 = ipaddress.ip_network("169.254.0.0/16")
LINK_LOCAL_V6 = ipaddress.ip_network("fe80::/10")
ULA_V6 = ipaddress.ip_network("fc00::/7")
RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)

DEFAULT_AUTH_TOKEN_ENV = "WOLFEPACK_LAN_M4_TOKEN"
DEFAULT_TIMEOUT = 5.0

EXIT_OK = 0
EXIT_PROBE_FAILED = 1
EXIT_CONFIG_ERROR = 2


class ProbeConfigError(ValueError):
    """Raised when CLI input or endpoint URL violates safety rules."""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP redirects so SSRF validation cannot be bypassed via 30x."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code, f"redirect blocked ({msg})", headers, fp
        )


def token_fingerprint(token: Optional[str]) -> Optional[str]:
    """Return a non-reversible SHA-256 fingerprint prefix for a bearer token."""
    if not token:
        return None
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:12]
    return f"sha256:{digest}"


def redact_secrets(text: str, token: Optional[str]) -> str:
    """Replace any occurrence of the raw bearer token with [REDACTED]."""
    if not text or not token:
        return text
    return text.replace(token, "[REDACTED]")


def validate_endpoint_url(url: str, allow_public: bool = False) -> str:
    """Validate an inference endpoint URL against SSRF rules.

    Permitted schemes: http, https.
    Always blocked: embedded credentials, 0.0.0.0, ::, 169.254.0.0/16, fe80::/10.
    Unless allow_public=True, only loopback, RFC1918, Tailscale CGNAT
    (100.64.0.0/10), *.local, and *.ts.net hostnames are permitted.
    """
    raw = (url or "").strip()
    if not raw:
        raise ProbeConfigError("endpoint URL must not be empty")

    parsed = urllib.parse.urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ProbeConfigError(
            f"unsupported URL scheme '{scheme or '<none>'}' (only http/https allowed)"
        )

    if parsed.username is not None or parsed.password is not None:
        raise ProbeConfigError("embedded credentials in URL are forbidden")

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ProbeConfigError("endpoint URL is missing a hostname")

    # Reject unspecified wildcard addresses unconditionally.
    if host in ("0.0.0.0", "::"):
        raise ProbeConfigError(f"wildcard address '{host}' is blocked")

    # Reject octal, leading-zero, hex, decimal, or shorthand IPv4 representations.
    if NUMERIC_OR_HEX_HOST_RE.match(host) and not STRICT_IPV4_RE.match(host):
        raise ProbeConfigError(
            f"ambiguous/non-canonical numeric IP '{host}' is blocked "
            "(octal, hex, decimal, and shorthand IPv4 are rejected)"
        )

    ip_obj: Optional[ipaddress.IPv4Address | ipaddress.IPv6Address] = None
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        if ip_obj.is_unspecified:
            raise ProbeConfigError(f"unspecified address '{host}' is blocked")
        if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in LINK_LOCAL_V4:
            raise ProbeConfigError(f"link-local/metadata IP '{host}' is blocked")
        if isinstance(ip_obj, ipaddress.IPv6Address) and (
            ip_obj in LINK_LOCAL_V6 or ip_obj.is_link_local
        ):
            raise ProbeConfigError(f"link-local IPv6 '{host}' is blocked")
        if not allow_public and isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj in ULA_V6:
            raise ProbeConfigError(f"ULA IPv6 '{host}' is blocked")
        # Handle IPv4-mapped IPv6 addresses (e.g. ::ffff:169.254.169.254).
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            mapped = ip_obj.ipv4_mapped
            if mapped in LINK_LOCAL_V4 or mapped.is_unspecified:
                raise ProbeConfigError(f"mapped blocked IP '{host}' is blocked")
            ip_obj = mapped

        if not allow_public:
            is_allowed = (
                ip_obj.is_loopback
                or (
                    isinstance(ip_obj, ipaddress.IPv4Address)
                    and (
                        ip_obj in TAILSCALE_CGNAT
                        or any(ip_obj in net for net in RFC1918_NETWORKS)
                    )
                )
            )
            if not is_allowed:
                raise ProbeConfigError(
                    f"public IP '{host}' is blocked by default (pass --allow-public to override)"
                )
    else:
        if not allow_public:
            allowed_host = (
                host == "localhost"
                or host.endswith(".local")
                or host.endswith(".ts.net")
            )
            if not allowed_host:
                raise ProbeConfigError(
                    f"public hostname '{host}' is blocked by default "
                    "(use loopback, RFC1918, Tailscale 100.64.0.0/10, .local, .ts.net, "
                    "or pass --allow-public)"
                )

    # Normalize trailing slash off path while keeping base path if supplied.
    clean_path = parsed.path.rstrip("/")
    netloc = parsed.netloc
    return urllib.parse.urlunsplit((scheme, netloc, clean_path, "", ""))


def default_transport(
    method: str,
    url: str,
    headers: Dict[str, str],
    body: Optional[bytes],
    timeout: float,
) -> TransportResponse:
    """HTTP transport backed by urllib.request with redirects disabled."""
    opener = urllib.request.build_opener(_NoRedirectHandler)
    req = urllib.request.Request(url=url, data=body, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read()
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        payload = exc.read() if exc.fp is not None else b""
        return int(exc.code), resp_headers, payload


def _build_headers(token: Optional[str], json_body: bool = False) -> Dict[str, str]:
    headers: Dict[str, str] = {"Accept": "application/json"}
    if json_body:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _parse_json_bytes(raw: bytes) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, UnicodeDecodeError):
        return None


def _safe_error(exc: Exception, token: Optional[str]) -> str:
    return redact_secrets(f"{type(exc).__name__}: {exc}", token)


def probe_node(
    url: str,
    *,
    auth_token_env: str = DEFAULT_AUTH_TOKEN_ENV,
    token: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT,
    model: Optional[str] = None,
    skip_chat: bool = False,
    check_anthropic: bool = False,
    allow_public: bool = False,
    dry_run: bool = False,
    transport: Optional[TransportFn] = None,
) -> Dict[str, Any]:
    """Run health, /v1/models, /v1/chat/completions, and optional /v1/messages probes."""
    base_url = validate_endpoint_url(url, allow_public=allow_public)
    if timeout <= 0:
        raise ProbeConfigError("--timeout must be > 0")

    effective_token = token if token is not None else os.environ.get(auth_token_env, "")
    effective_token = effective_token or ""
    auth_info = {
        "env_var": auth_token_env,
        "configured": bool(effective_token),
        "fingerprint": token_fingerprint(effective_token),
        "header_redacted": "Bearer [REDACTED]" if effective_token else None,
    }

    planned_checks = ["GET /health", "GET /v1/models"]
    if not skip_chat:
        planned_checks.append("POST /v1/chat/completions (max_tokens=8)")
    if check_anthropic:
        planned_checks.append("POST /v1/messages (max_tokens=8)")

    if dry_run:
        return {
            "mode": "dry-run",
            "ok": True,
            "base_url": base_url,
            "allow_public": allow_public,
            "timeout_s": timeout,
            "auth": auth_info,
            "planned_checks": planned_checks,
            "checks": {},
            "models": [],
        }

    fn = transport or default_transport
    checks: Dict[str, Any] = {}
    discovered_models: List[str] = []

    # 1. Optional /health probe
    health_url = f"{base_url}/health"
    t0 = time.perf_counter()
    try:
        status, _, body = fn("GET", health_url, _build_headers(effective_token), None, timeout)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        checks["health"] = {
            "ok": 200 <= status < 300,
            "status": status,
            "latency_ms": latency_ms,
        }
    except Exception as exc:
        checks["health"] = {
            "ok": False,
            "status": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "error": _safe_error(exc, effective_token),
        }

    # 2. /v1/models discovery probe (required)
    models_url = f"{base_url}/v1/models"
    t0 = time.perf_counter()
    try:
        status, _, body = fn("GET", models_url, _build_headers(effective_token), None, timeout)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        data = _parse_json_bytes(body)
        if 200 <= status < 300 and data and isinstance(data.get("data"), list):
            for entry in data["data"]:
                if isinstance(entry, dict) and isinstance(entry.get("id"), str):
                    discovered_models.append(entry["id"])
        checks["models"] = {
            "ok": 200 <= status < 300 and (data is not None),
            "status": status,
            "latency_ms": latency_ms,
            "count": len(discovered_models),
            "models": discovered_models,
        }
        if not checks["models"]["ok"]:
            snippet = redact_secrets(body.decode("utf-8", errors="replace")[:200], effective_token)
            checks["models"]["detail"] = snippet
    except Exception as exc:
        checks["models"] = {
            "ok": False,
            "status": None,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 2),
            "error": _safe_error(exc, effective_token),
        }

    chosen_model = model or (discovered_models[0] if discovered_models else "")

    # 3. Tiny non-destructive /v1/chat/completions smoke ping
    if not skip_chat:
        chat_url = f"{base_url}/v1/chat/completions"
        if not chosen_model:
            checks["chat_completions"] = {
                "ok": False,
                "status": None,
                "error": "no model discovered from /v1/models and --model not provided",
            }
        else:
            payload = json.dumps(
                {
                    "model": chosen_model,
                    "messages": [{"role": "user", "content": "Reply with OK"}],
                    "max_tokens": 8,
                    "temperature": 0,
                    "stream": False,
                }
            ).encode("utf-8")
            t0 = time.perf_counter()
            try:
                status, _, body = fn(
                    "POST",
                    chat_url,
                    _build_headers(effective_token, json_body=True),
                    payload,
                    timeout,
                )
                total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                data = _parse_json_bytes(body)
                completion_tokens = None
                content_preview = None
                if data:
                    usage = data.get("usage")
                    if isinstance(usage, dict) and isinstance(usage.get("completion_tokens"), int):
                        completion_tokens = usage["completion_tokens"]
                    choices = data.get("choices")
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        msg = choices[0].get("message")
                        if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                            content_preview = redact_secrets(msg["content"][:64], effective_token)
                checks["chat_completions"] = {
                    "ok": 200 <= status < 300 and (data is not None),
                    "status": status,
                    "model": chosen_model,
                    "ttft_ms": total_ms,
                    "total_ms": total_ms,
                    "completion_tokens": completion_tokens,
                    "preview": content_preview,
                }
            except Exception as exc:
                checks["chat_completions"] = {
                    "ok": False,
                    "status": None,
                    "model": chosen_model,
                    "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "error": _safe_error(exc, effective_token),
                }

    # 4. Optional Anthropic /v1/messages surface readiness check
    if check_anthropic:
        anth_url = f"{base_url}/v1/messages"
        if not chosen_model:
            checks["anthropic_messages"] = {
                "ok": False,
                "status": None,
                "error": "no model discovered from /v1/models and --model not provided",
            }
        else:
            headers = _build_headers(effective_token, json_body=True)
            headers["anthropic-version"] = "2023-06-01"
            if effective_token:
                headers["x-api-key"] = effective_token
            payload = json.dumps(
                {
                    "model": chosen_model,
                    "messages": [{"role": "user", "content": "Reply with OK"}],
                    "max_tokens": 8,
                }
            ).encode("utf-8")
            t0 = time.perf_counter()
            try:
                status, _, body = fn("POST", anth_url, headers, payload, timeout)
                total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                data = _parse_json_bytes(body)
                checks["anthropic_messages"] = {
                    "ok": 200 <= status < 300 and (data is not None),
                    "status": status,
                    "model": chosen_model,
                    "total_ms": total_ms,
                }
            except Exception as exc:
                checks["anthropic_messages"] = {
                    "ok": False,
                    "status": None,
                    "model": chosen_model,
                    "total_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                    "error": _safe_error(exc, effective_token),
                }

    required_ok = bool(checks.get("models", {}).get("ok"))
    if not skip_chat:
        required_ok = required_ok and bool(checks.get("chat_completions", {}).get("ok"))
    if check_anthropic:
        required_ok = required_ok and bool(checks.get("anthropic_messages", {}).get("ok"))

    return {
        "mode": "live",
        "ok": required_ok,
        "base_url": base_url,
        "allow_public": allow_public,
        "timeout_s": timeout,
        "auth": auth_info,
        "models": discovered_models,
        "checks": checks,
    }


def format_report_text(result: Dict[str, Any]) -> str:
    """Format a probe result dictionary as human-readable plain text."""
    lines: List[str] = []
    status_label = "OK" if result.get("ok") else "FAIL"
    lines.append(f"[lan-node-probe] {status_label} ({result.get('mode')}) url={result.get('base_url')}")
    auth = result.get("auth") or {}
    if auth.get("configured"):
        lines.append(
            f"  auth: env={auth.get('env_var')} configured=True fingerprint={auth.get('fingerprint')}"
        )
    else:
        lines.append(f"  auth: env={auth.get('env_var')} configured=False")

    if result.get("mode") == "dry-run":
        lines.append("  planned_checks:")
        for item in result.get("planned_checks", []):
            lines.append(f"    - {item}")
        return "\n".join(lines)

    models = result.get("models") or []
    lines.append(f"  models ({len(models)}): {', '.join(models) if models else '<none>'}")
    for name, info in (result.get("checks") or {}).items():
        ok_str = "PASS" if info.get("ok") else "FAIL"
        ms = info.get("total_ms", info.get("latency_ms"))
        status = info.get("status")
        extra = f" err={info.get('error')}" if info.get("error") else ""
        lines.append(f"  - {name}: {ok_str} status={status} ms={ms}{extra}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="SSRF-safe LAN/Tailscale inference node probe CLI (stdlib only)."
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Target base URL (optional; defaults to saved ~/.wolfepack/lan-node.json or remote-nodes.json)",
    )
    parser.add_argument(
        "--auth-token-env",
        default=None,
        help=f"Env var holding bearer token (default: saved config or {DEFAULT_AUTH_TOKEN_ENV})",
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="Request timeout (s)")
    parser.add_argument("--model", default=None, help="Explicit model ID for smoke ping")
    parser.add_argument("--skip-chat", action="store_true", help="Skip /v1/chat/completions smoke ping")
    parser.add_argument(
        "--check-anthropic",
        action="store_true",
        help="Probe /v1/messages Anthropic surface readiness",
    )
    parser.add_argument(
        "--allow-public",
        action="store_true",
        default=False,
        help="Allow public IPs/hostnames (default False; link-local always blocked)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print probe plan with zero network calls")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    target_url = args.url
    auth_env = args.auth_token_env
    if not target_url or not auth_env:
        saved = resolve_default_probe_target()
        if not target_url:
            if saved and saved.get("url"):
                target_url = str(saved["url"])
            else:
                msg = "no LAN node configured. Run `howl node init` or pass --url"
                if args.json:
                    print(json.dumps({"ok": False, "error": msg}, indent=2))
                else:
                    print(f"[lan-node-probe] CONFIG ERROR: {msg}", file=sys.stderr)
                return EXIT_CONFIG_ERROR
        if not auth_env:
            auth_env = (
                str(saved["auth_token_env"])
                if saved and saved.get("auth_token_env")
                else DEFAULT_AUTH_TOKEN_ENV
            )
    try:
        result = probe_node(
            target_url,
            auth_token_env=auth_env,
            timeout=args.timeout,
            model=args.model,
            skip_chat=args.skip_chat,
            check_anthropic=args.check_anthropic,
            allow_public=args.allow_public,
            dry_run=args.dry_run,
        )
    except ProbeConfigError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"[lan-node-probe] CONFIG ERROR: {exc}", file=sys.stderr)
        return EXIT_CONFIG_ERROR

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(format_report_text(result))
    return EXIT_OK if result.get("ok") else EXIT_PROBE_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
