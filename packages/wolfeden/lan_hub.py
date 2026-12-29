"""Same-Network LAN / Tailscale Hub Mode and Token Auth Gate for WolfeDen (wp-u06).

Provides:
- Loopback vs. non-loopback address and bind-host classification.
- Cryptographic 32-byte URL-safe pairing token storage with owner-only permissions
  and atomic rotation.
- Constant-time Bearer token and HMAC-derived ``HttpOnly; SameSite=Lax`` cookie
  verification so non-loopback requests are blocked with ``401 Unauthorized``
  while local loopback (``127.0.0.1`` / ``::1``) stays frictionless.
- Zero-dependency local LAN / Tailscale IPv4 discovery.
- Self-contained, ISO/IEC 18004 Byte-mode QR code generator (Versions 1-10,
  ECC Level L, Reed-Solomon GF(256)) rendering dark/light-safe inline SVG with
  zero external CDN or third-party dependencies.
"""

from __future__ import annotations

import hashlib
import hmac
import http.cookies
import ipaddress
import json
import os
import pathlib
import secrets
import socket
import stat
import threading
import time
import urllib.parse
from typing import Any

# ---------------------------------------------------------------------------
# Constants & Sandboxable Paths
# ---------------------------------------------------------------------------

DEFAULT_LAN_TOKEN_PATH = pathlib.Path.home() / ".wolfepack" / "lan-hub-token.json"
LAN_AUTH_COOKIE_NAME = "wolfeden_lan_auth"
LAN_AUTH_COOKIE_MAX_AGE = 30 * 86400  # 30 days
DEFAULT_LAN_BIND_HOST = "0.0.0.0"

_TOKEN_LOCK = threading.RLock()
_COOKIE_HMAC_DOMAIN = b"wolfeden-lan-hub-session-v1"

# Unauthenticated non-loopback paths allowed when LAN gate is active.
_EXEMPT_GET_PATHS = frozenset({
    "/api/health",
    "/pair",
})
_EXEMPT_POST_PATHS = frozenset({
    "/api/lan-hub/pair",
    "/api/mobile/pair/accept",
    "/api/mobile/session/refresh",
})


def _resolve_token_path(token_path: pathlib.Path | str | None = None) -> pathlib.Path:
    if token_path is not None:
        return pathlib.Path(token_path)
    env_override = os.environ.get("WOLFEPACK_LAN_TOKEN_PATH", "").strip()
    if env_override:
        return pathlib.Path(env_override).expanduser()
    return DEFAULT_LAN_TOKEN_PATH


# ---------------------------------------------------------------------------
# Loopback & Host Classification
# ---------------------------------------------------------------------------


def _normalize_ip_str(raw: str | None) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    if text.startswith("[") and "]" in text:
        text = text[1:text.index("]")]
    if "%" in text:
        text = text.split("%", 1)[0]
    return text.strip()


def is_loopback_address(remote_addr: str | None) -> bool:
    """Return True iff ``remote_addr`` is a loopback IP (127.0.0.0/8, ::1, or ::ffff:127.x)."""
    norm = _normalize_ip_str(remote_addr)
    if not norm:
        return False
    try:
        ip = ipaddress.ip_address(norm)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return bool(ip.ipv4_mapped.is_loopback)
    return bool(ip.is_loopback)


def is_non_loopback_bind_host(host: str | None) -> bool:
    """Return True when ``host`` binds beyond local loopback (e.g. 0.0.0.0, ::, LAN IP)."""
    norm = _normalize_ip_str(host).lower()
    if not norm:
        return False
    if norm == "localhost":
        return False
    if norm in ("0.0.0.0", "::", "*"):
        return True
    return not is_loopback_address(norm)


def validate_lan_bind_host(raw: Any) -> str:
    """Validate and normalize ``lan_hub_host`` (empty defaults to ``0.0.0.0``)."""
    if raw is None:
        return DEFAULT_LAN_BIND_HOST
    if not isinstance(raw, str):
        raise ValueError("lan_hub_host must be a string")
    cleaned = _normalize_ip_str(raw)
    if not cleaned:
        return DEFAULT_LAN_BIND_HOST
    if cleaned.lower() == "localhost":
        return "127.0.0.1"
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError as exc:
        raise ValueError("lan_hub_host must be a valid IPv4 or IPv6 bind address (e.g. 0.0.0.0)") from exc
    return str(ip)


def effective_bind_host(cfg: dict[str, Any] | None, cli_host: str | None = None) -> str:
    """Resolve the bind host for server startup (explicit CLI ``--host`` wins)."""
    if cli_host is not None and str(cli_host).strip():
        return str(cli_host).strip()
    cfg_d = cfg if isinstance(cfg, dict) else {}
    if bool(cfg_d.get("lan_hub_enabled", False)):
        try:
            return validate_lan_bind_host(cfg_d.get("lan_hub_host") or DEFAULT_LAN_BIND_HOST)
        except ValueError:
            return DEFAULT_LAN_BIND_HOST
    return "127.0.0.1"


def _is_loopback_host_arg(value: str | None) -> bool:
    norm = _normalize_ip_str(value).lower()
    if not norm:
        return False
    return norm == "localhost" or is_loopback_address(norm)


def strip_inherited_loopback_host_args(
    argv: list[str] | tuple[str, ...],
    cfg: dict[str, Any] | None,
) -> list[str]:
    """Drop stale loopback ``--host`` flags on restart when LAN Hub is enabled.

    When ``lan_hub_enabled`` is True and ``--explicit-host`` is absent, any
    inherited ``--host <loopback>`` or ``--host=<loopback>`` option (e.g. from
    an initial launcher invocation before LAN Hub was toggled on) is removed so
    ``effective_bind_host`` resolves ``lan_hub_host`` (default ``0.0.0.0``).
    Non-loopback ``--host`` values and ``--explicit-host`` overrides are kept.
    """
    args = list(argv)
    cfg_d = cfg if isinstance(cfg, dict) else {}
    if not bool(cfg_d.get("lan_hub_enabled", False)):
        return args
    if any(tok == "--explicit-host" for tok in args):
        return args
    out: list[str] = []
    i = 0
    stop_parsing = False
    while i < len(args):
        tok = args[i]
        if stop_parsing:
            out.append(tok)
            i += 1
            continue
        if tok == "--":
            stop_parsing = True
            out.append(tok)
            i += 1
            continue
        if tok == "--host" and i + 1 < len(args):
            if _is_loopback_host_arg(args[i + 1]):
                i += 2
                continue
            out.append(tok)
            out.append(args[i + 1])
            i += 2
            continue
        if tok.startswith("--host="):
            val = tok.split("=", 1)[1]
            if _is_loopback_host_arg(val):
                i += 1
                continue
        out.append(tok)
        i += 1
    return out


def is_gate_active(cfg: dict[str, Any] | None = None, bound_host: str | None = None) -> bool:
    """True whenever LAN Hub Mode is enabled OR the server bound a non-loopback host."""
    cfg_d = cfg if isinstance(cfg, dict) else {}
    if bool(cfg_d.get("lan_hub_enabled", False)):
        return True
    if bound_host and is_non_loopback_bind_host(bound_host):
        return True
    return False


# ---------------------------------------------------------------------------
# Pairing Token Storage & Constant-Time Auth Verification
# ---------------------------------------------------------------------------


def _set_owner_only_permissions(path: pathlib.Path) -> None:
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass


def _write_token_file(path: pathlib.Path, token: str, rotated_at: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = time.time() if rotated_at is None else float(rotated_at)
    payload = {
        "lan_hub_token": token,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)),
    }
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    raw = json.dumps(payload, indent=2) + "\n"
    try:
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, raw.encode("utf-8"))
        finally:
            os.close(fd)
    except OSError:
        tmp.write_text(raw, encoding="utf-8", newline="\n")
    _set_owner_only_permissions(tmp)
    tmp.replace(path)
    _set_owner_only_permissions(path)


def _read_token_file(path: pathlib.Path) -> tuple[str | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    tok = str(data.get("lan_hub_token") or "").strip()
    upd = str(data.get("updated_at") or "").strip() or None
    if len(tok) < 16:
        return None, None
    return tok, upd


def ensure_lan_token(
    *,
    cfg: dict[str, Any] | None = None,
    token_path: pathlib.Path | str | None = None,
) -> tuple[str, str | None]:
    """Return ``(token, updated_at_iso)``, auto-generating and persisting if missing."""
    path = _resolve_token_path(token_path)
    with _TOKEN_LOCK:
        tok, upd = _read_token_file(path)
        if tok:
            return tok, upd
        # Fallback if a legacy/test config dict already carries a strong token.
        cfg_d = cfg if isinstance(cfg, dict) else {}
        cfg_tok = str(cfg_d.get("lan_hub_token") or "").strip()
        if len(cfg_tok) >= 16:
            _write_token_file(path, cfg_tok)
            _, upd2 = _read_token_file(path)
            return cfg_tok, upd2
        new_tok = secrets.token_urlsafe(32)
        _write_token_file(path, new_tok)
        _, upd3 = _read_token_file(path)
        return new_tok, upd3


def rotate_lan_token(token_path: pathlib.Path | str | None = None) -> tuple[str, str]:
    """Generate and persist a fresh 32-byte URL-safe token, invalidating old sessions."""
    path = _resolve_token_path(token_path)
    with _TOKEN_LOCK:
        new_tok = secrets.token_urlsafe(32)
        _write_token_file(path, new_tok)
        _, upd = _read_token_file(path)
        return new_tok, upd or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def compute_session_cookie_value(token: str) -> str:
    """Derive the HMAC-SHA256 cookie value bound to the active pairing token."""
    return hmac.new(
        token.encode("utf-8"),
        _COOKIE_HMAC_DOMAIN,
        hashlib.sha256,
    ).hexdigest()


def verify_pairing_token(candidate: str | None, active_token: str) -> bool:
    """Constant-time verification of a raw pairing/Bearer token."""
    if not candidate or not active_token:
        return False
    cand = str(candidate).strip()
    if not cand:
        return False
    return hmac.compare_digest(cand.encode("utf-8"), active_token.encode("utf-8"))


def verify_session_cookie(cookie_value: str | None, active_token: str) -> bool:
    """Constant-time verification of the ``wolfeden_lan_auth`` session cookie."""
    if not cookie_value or not active_token:
        return False
    cand = str(cookie_value).strip()
    if not cand:
        return False
    expected = compute_session_cookie_value(active_token)
    return hmac.compare_digest(cand.encode("utf-8"), expected.encode("utf-8"))


def build_auth_cookie_header(token: str, *, secure: bool = False) -> str:
    """Build the ``Set-Cookie`` header value with ``HttpOnly; SameSite=Lax; Path=/``."""
    val = compute_session_cookie_value(token)
    parts = [
        f"{LAN_AUTH_COOKIE_NAME}={val}",
        "Path=/",
        f"Max-Age={LAN_AUTH_COOKIE_MAX_AGE}",
        "HttpOnly",
        "SameSite=Lax",
    ]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def extract_cookie_value(headers: Any, name: str = LAN_AUTH_COOKIE_NAME) -> str | None:
    """Extract a named cookie from an HTTP headers mapping."""
    if headers is None:
        return None
    raw = headers.get("Cookie") if hasattr(headers, "get") else None
    if not raw:
        return None
    jar = http.cookies.SimpleCookie()
    try:
        jar.load(str(raw))
    except http.cookies.CookieError:
        # Fallback lightweight parse if an unrelated cookie has non-RFC chars.
        for chunk in str(raw).split(";"):
            if "=" not in chunk:
                continue
            k, v = chunk.split("=", 1)
            if k.strip() == name:
                return v.strip().strip('"')
        return None
    morsel = jar.get(name)
    return morsel.value if morsel is not None else None


def extract_bearer_token(headers: Any) -> str | None:
    """Extract ``Bearer <token>`` from the ``Authorization`` header."""
    if headers is None:
        return None
    raw = headers.get("Authorization") if hasattr(headers, "get") else None
    if not raw:
        return None
    text = str(raw).strip()
    if len(text) > 7 and text[:7].lower() == "bearer ":
        return text[7:].strip() or None
    return None


def is_request_authenticated(
    *,
    remote_addr: str | None,
    headers: Any,
    cfg: dict[str, Any] | None = None,
    bound_host: str | None = None,
    token_path: pathlib.Path | str | None = None,
) -> tuple[bool, str]:
    """Check whether an incoming request satisfies LAN Hub auth.

    Returns ``(allowed, auth_method)`` where ``auth_method`` is one of:
    ``"gate_inactive"``, ``"loopback"``, ``"bearer"``, ``"cookie"``, or ``"denied"``.
    """
    if is_loopback_address(remote_addr):
        return True, "loopback"
    if not is_gate_active(cfg, bound_host):
        return True, "gate_inactive"
    active_token, _ = ensure_lan_token(cfg=cfg, token_path=token_path)
    bearer = extract_bearer_token(headers)
    if bearer and verify_pairing_token(bearer, active_token):
        return True, "bearer"
    cookie_val = extract_cookie_value(headers)
    if cookie_val and verify_session_cookie(cookie_val, active_token):
        return True, "cookie"
    return False, "denied"


def is_exempt_path(method: str, path: str) -> bool:
    """True for the minimal unauthenticated endpoints allowed through the LAN gate."""
    m = str(method or "").upper()
    p = str(path or "")
    if m == "GET" and p in _EXEMPT_GET_PATHS:
        return True
    if m == "POST" and p in _EXEMPT_POST_PATHS:
        return True
    return False


# ---------------------------------------------------------------------------
# Local LAN / Tailscale IP Discovery & Status Payload
# ---------------------------------------------------------------------------


def _ip_sort_key(ip_str: str) -> tuple[int, str]:
    try:
        ip = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return (99, ip_str)
    # 1. RFC1918 LAN (192.168/16, 10/8, 172.16/12)
    if ip.is_private and not ip.is_loopback and not ip.is_link_local:
        if ip_str.startswith("192.168."):
            return (0, ip_str)
        if ip_str.startswith("10."):
            return (1, ip_str)
        return (2, ip_str)
    # 2. Tailscale / CGNAT (100.64.0.0/10)
    if ip in ipaddress.IPv4Network("100.64.0.0/10"):
        return (3, ip_str)
    return (4, ip_str)


def discover_lan_ips() -> list[str]:
    """Discover non-loopback, non-link-local IPv4 addresses on this host."""
    found: set[str] = set()

    def _add(cand: str) -> None:
        try:
            ip = ipaddress.IPv4Address(cand.strip())
        except ValueError:
            return
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast:
            return
        found.add(str(ip))

    # Primary outbound interface via OS routing table (no packets transmitted).
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.2)
            sock.connect(("10.255.255.255", 1))
            _add(sock.getsockname()[0])
    except OSError:
        pass

    # All hostname-bound IPv4 interfaces (captures secondary Wi-Fi / Tailscale NICs).
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if info and len(info) >= 5 and info[4]:
                _add(str(info[4][0]))
    except OSError:
        pass

    return sorted(found, key=_ip_sort_key)


def build_lan_hub_status(
    *,
    cfg: dict[str, Any] | None,
    bound_host: str,
    port: int,
    include_secret: bool = False,
    token_path: pathlib.Path | str | None = None,
    lan_ips: list[str] | None = None,
) -> dict[str, Any]:
    """Build the ``/api/lan-hub/status`` response dictionary.

    ``include_secret`` MUST only be True for loopback or already-authenticated
    callers; unauthenticated remote callers must never receive the pairing token
    or pairing QR code.
    """
    cfg_d = cfg if isinstance(cfg, dict) else {}
    enabled = bool(cfg_d.get("lan_hub_enabled", False))
    try:
        configured_host = validate_lan_bind_host(cfg_d.get("lan_hub_host") or DEFAULT_LAN_BIND_HOST)
    except ValueError:
        configured_host = DEFAULT_LAN_BIND_HOST
    cur_host = _normalize_ip_str(bound_host) or "127.0.0.1"
    cur_port = int(port or 4100)
    cur_is_non_loopback = is_non_loopback_bind_host(cur_host)
    if lan_ips is not None:
        ips = list(lan_ips)
    elif enabled or cur_is_non_loopback or include_secret:
        ips = discover_lan_ips()
    else:
        # Skip NIC/DNS enumeration on routine /api/config polls while LAN Hub is off.
        ips = []
    lan_urls = [f"http://{ip}:{cur_port}" for ip in ips]

    # Determine whether the running socket bind matches the saved toggle/host.
    if enabled:
        requires_restart = (not cur_is_non_loopback) or (
            configured_host not in ("0.0.0.0", "::") and cur_host != configured_host
        )
    else:
        requires_restart = cur_is_non_loopback

    primary_url = lan_urls[0] if lan_urls else (
        f"http://{configured_host}:{cur_port}"
        if configured_host not in ("0.0.0.0", "::")
        else f"http://127.0.0.1:{cur_port}"
    )

    gate_active = is_gate_active(cfg_d, cur_host)
    result: dict[str, Any] = {
        "ok": True,
        "enabled": enabled,
        "gate_active": gate_active,
        "bind_host": cur_host,
        "configured_host": configured_host,
        "port": cur_port,
        "lan_ips": ips,
        "lan_urls": lan_urls,
        "primary_lan_url": primary_url,
        "requires_restart": bool(requires_restart),
        "loopback_trusted": True,
    }

    if include_secret:
        token, updated_at = ensure_lan_token(cfg=cfg_d, token_path=token_path)
        pairing_url = f"{primary_url}/pair?token={urllib.parse.quote(token, safe='')}"
        result["token_updated_at"] = updated_at
        result["token_preview"] = f"{token[:6]}...{token[-4:]}" if len(token) >= 12 else "***"
        result["pairing_url"] = pairing_url
        result["qr_svg"] = generate_qr_svg(pairing_url)
    return result


# ---------------------------------------------------------------------------
# Minimal Dark/Light-Safe Pairing HTML Page (Returned on Unauthenticated 401)
# ---------------------------------------------------------------------------


def render_pairing_page_html(*, error_message: str = "") -> str:
    """Self-contained dark/light-safe pairing prompt (zero external CDN assets)."""
    err_html = ""
    if error_message:
        safe_err = (
            error_message.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )
        err_html = f'<div class="err" role="alert">{safe_err}</div>'
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>WolfeDen LAN Hub &mdash; Pair Device</title>
<style>
  :root {{
    color-scheme: light dark;
    --bg: #f6f4ef;
    --surface: #ffffff;
    --border: #dcd6ca;
    --text: #1c1917;
    --muted: #57534e;
    --accent: #d97706;
    --danger: #dc2626;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #111214;
      --surface: #181a1f;
      --border: #2a2e37;
      --text: #f3f4f6;
      --muted: #9ca3af;
      --accent: #f59e0b;
      --danger: #f87171;
    }}
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 20px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }}
  .card {{
    width: 100%;
    max-width: 420px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 24px;
    box-shadow: 0 12px 32px rgba(0,0,0,0.12);
  }}
  h1 {{ margin: 0 0 8px; font-size: 19px; }}
  p {{ margin: 0 0 16px; font-size: 13.5px; line-height: 1.5; color: var(--muted); }}
  label {{ display: block; font-size: 12px; font-weight: 600; margin-bottom: 6px; }}
  input {{
    width: 100%;
    padding: 10px 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--text);
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 13px;
  }}
  button {{
    margin-top: 12px;
    width: 100%;
    padding: 10px 14px;
    border: 0;
    border-radius: 8px;
    background: var(--accent);
    color: #111214;
    font-weight: 700;
    font-size: 13.5px;
    cursor: pointer;
  }}
  button:disabled {{ opacity: 0.6; cursor: default; }}
  .err {{
    margin-bottom: 12px;
    padding: 9px 11px;
    border-radius: 8px;
    border: 1px solid var(--danger);
    color: var(--danger);
    font-size: 12.5px;
  }}
</style>
</head>
<body>
  <main class="card">
    <h1>Pair with WolfeDen LAN Hub</h1>
    <p>This WolfeDen hub requires a pairing token for non-loopback devices. Scan the QR code or copy the pairing token from <strong>Settings &rarr; LAN Hub Access</strong> on the host workstation.</p>
    {err_html}
    <div id="jsErr" class="err" style="display:none" role="alert"></div>
    <form id="pairForm" method="POST" action="/api/lan-hub/pair">
      <label for="tokenInput">Pairing Token</label>
      <input id="tokenInput" name="token" type="password" autocomplete="off" placeholder="Paste LAN Hub token..." required>
      <button id="pairBtn" type="submit">Pair This Device</button>
    </form>
  </main>
  <script>
  (function () {{
    var form = document.getElementById("pairForm");
    var input = document.getElementById("tokenInput");
    var btn = document.getElementById("pairBtn");
    var errEl = document.getElementById("jsErr");
    form.addEventListener("submit", async function (ev) {{
      ev.preventDefault();
      var tok = (input.value || "").trim();
      if (!tok) return;
      btn.disabled = true;
      errEl.style.display = "none";
      try {{
        var res = await fetch("/api/lan-hub/pair", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ token: tok }}),
        }});
        var data = await res.json().catch(function () {{ return {{}}; }});
        if (res.ok && data.ok) {{
          window.location.href = "/";
          return;
        }}
        errEl.textContent = data.error || "Invalid pairing token.";
        errEl.style.display = "block";
      }} catch (e) {{
        errEl.textContent = "Connection error while pairing.";
        errEl.style.display = "block";
      }} finally {{
        btn.disabled = false;
      }}
    }});
  }})();
  </script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Pure-Python ISO/IEC 18004 QR Code Generator (Byte Mode, ECC-L, V1-V10)
# ---------------------------------------------------------------------------

# GF(256) log / antilog tables with primitive polynomial 0x11d (x^8+x^4+x^3+x^2+1).
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator_poly(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        next_poly = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for j, coef in enumerate(poly):
            next_poly[j] ^= coef
            next_poly[j + 1] ^= _gf_mul(coef, root)
        poly = next_poly
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator_poly(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


# Version table for ECC Level L (Versions 1..10):
# version -> (total_codewords, ec_per_block, group1_blocks, group1_data, group2_blocks, group2_data, align_centers)
_QR_V_L: dict[int, tuple[int, int, int, int, int, int, tuple[int, ...]]] = {
    1:  (26,  7,  1, 19, 0, 0, ()),
    2:  (44,  10, 1, 34, 0, 0, (6, 18)),
    3:  (70,  15, 1, 55, 0, 0, (6, 22)),
    4:  (100, 20, 1, 80, 0, 0, (6, 26)),
    5:  (134, 26, 1, 108, 0, 0, (6, 30)),
    6:  (172, 18, 2, 68, 0, 0, (6, 34)),
    7:  (196, 20, 2, 78, 0, 0, (6, 22, 38)),
    8:  (242, 24, 2, 97, 0, 0, (6, 24, 42)),
    9:  (292, 30, 2, 116, 0, 0, (6, 26, 46)),
    10: (346, 18, 2, 68, 2, 69, (6, 28, 50)),
}

# Precomputed 15-bit format strings for ECC Level L (bits 01) and masks 0..7.
_QR_FORMAT_L = (
    0x77C4, 0x72F3, 0x7DAA, 0x789D,
    0x662F, 0x6318, 0x6C41, 0x6976,
)

# Precomputed 18-bit version info strings for Versions 7..10.
_QR_VERSION_INFO = {
    7:  0x07C94,
    8:  0x085BC,
    9:  0x09A99,
    10: 0x0A4D3,
}


def _select_qr_version(byte_len: int) -> int:
    for ver in range(1, 11):
        _, _, g1_b, g1_d, g2_b, g2_d, _ = _QR_V_L[ver]
        data_cw = g1_b * g1_d + g2_b * g2_d
        cc_bits = 8 if ver <= 9 else 16
        # 4 mode bits + cc_bits + 8 * byte_len <= data_cw * 8
        if 4 + cc_bits + 8 * byte_len <= data_cw * 8:
            return ver
    raise ValueError("QR payload exceeds Version 10-L capacity")


def _encode_qr_codewords(payload_bytes: bytes, version: int) -> list[int]:
    _, ec_len, g1_b, g1_d, g2_b, g2_d, _ = _QR_V_L[version]
    total_data_cw = g1_b * g1_d + g2_b * g2_d
    bits: list[int] = []

    def _append_bits(val: int, count: int) -> None:
        for shift in range(count - 1, -1, -1):
            bits.append((val >> shift) & 1)

    # Byte mode indicator (0100) + character count indicator.
    _append_bits(0b0100, 4)
    _append_bits(len(payload_bytes), 8 if version <= 9 else 16)
    for b in payload_bytes:
        _append_bits(b, 8)

    # Terminator (up to 4 zero bits) + pad to byte boundary.
    max_bits = total_data_cw * 8
    term_len = min(4, max_bits - len(bits))
    bits.extend([0] * term_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    data_cw: list[int] = []
    for i in range(0, len(bits), 8):
        byte_val = 0
        for bit in bits[i:i + 8]:
            byte_val = (byte_val << 1) | bit
        data_cw.append(byte_val)

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(data_cw) < total_data_cw:
        data_cw.append(pad_bytes[pad_idx & 1])
        pad_idx += 1

    # Split into RS blocks and interleave.
    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for count, size in ((g1_b, g1_d), (g2_b, g2_d)):
        for _ in range(count):
            blk = data_cw[pos:pos + size]
            pos += size
            data_blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_len))

    interleaved: list[int] = []
    max_data_len = max(len(b) for b in data_blocks)
    for i in range(max_data_len):
        for blk in data_blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ec_len):
        for blk in ec_blocks:
            interleaved.append(blk[i])
    return interleaved


def _build_qr_matrix(text: str) -> list[list[int]]:
    payload = text.encode("utf-8")
    ver = _select_qr_version(len(payload))
    codewords = _encode_qr_codewords(payload, ver)
    size = 17 + 4 * ver
    grid: list[list[int]] = [[0] * size for _ in range(size)]
    func: list[list[bool]] = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            grid[r][c] = 1 if dark else 0
            func[r][c] = True

    # Finder patterns + 1-module white separator.
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    _set_func(r, c, in_outer and (on_border or in_center))

    # Timing patterns.
    for i in range(8, size - 8):
        dark = (i % 2 == 0)
        _set_func(6, i, dark)
        _set_func(i, 6, dark)

    # Alignment patterns.
    centers = _QR_V_L[ver][6]
    for ar in centers:
        for ac in centers:
            if func[ar][ac]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    _set_func(ar + dr, ac + dc, dark)

    # Reserve format info cells + dark module.
    for i in range(9):
        if not func[8][i]:
            _set_func(8, i, False)
        if not func[i][8]:
            _set_func(i, 8, False)
    for i in range(size - 8, size):
        _set_func(8, i, False)
        _set_func(i, 8, False)
    _set_func(size - 8, 8, True)

    # Version info for V7..V10.
    if ver in _QR_VERSION_INFO:
        vinfo = _QR_VERSION_INFO[ver]
        for i in range(18):
            bit = bool((vinfo >> i) & 1)
            r = i // 3
            c = size - 11 + (i % 3)
            _set_func(r, c, bit)
            _set_func(c, r, bit)

    # Place data bits in upward/downward 2-column zig-zag.
    bit_stream: list[int] = []
    for cw in codewords:
        for shift in range(7, -1, -1):
            bit_stream.append((cw >> shift) & 1)

    bit_idx = 0
    col = size - 1
    going_up = True
    while col > 0:
        if col == 6:
            col -= 1
        row_iter = range(size - 1, -1, -1) if going_up else range(size)
        for row in row_iter:
            for dc in (0, -1):
                c = col + dc
                if not func[row][c]:
                    grid[row][c] = bit_stream[bit_idx] if bit_idx < len(bit_stream) else 0
                    bit_idx += 1
        col -= 2
        going_up = not going_up

    # Evaluate masks 0..7 and select lowest penalty for best scannability.
    def _mask_bit(mask_id: int, r: int, c: int) -> bool:
        if mask_id == 0:
            return (r + c) % 2 == 0
        if mask_id == 1:
            return r % 2 == 0
        if mask_id == 2:
            return c % 3 == 0
        if mask_id == 3:
            return (r + c) % 3 == 0
        if mask_id == 4:
            return ((r // 2) + (c // 3)) % 2 == 0
        if mask_id == 5:
            return ((r * c) % 2) + ((r * c) % 3) == 0
        if mask_id == 6:
            return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
        return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0

    def _apply_format(mat: list[list[int]], mask_id: int) -> None:
        fmt = _QR_FORMAT_L[mask_id]
        for i in range(6):
            mat[8][i] = (fmt >> (14 - i)) & 1
        mat[8][7] = (fmt >> 8) & 1
        mat[8][8] = (fmt >> 7) & 1
        mat[7][8] = (fmt >> 6) & 1
        for i in range(6):
            mat[5 - i][8] = (fmt >> (5 - i)) & 1
        for i in range(7):
            mat[size - 1 - i][8] = (fmt >> (14 - i)) & 1
        for i in range(8):
            mat[8][size - 8 + i] = (fmt >> (7 - i)) & 1

    def _penalty(mat: list[list[int]]) -> int:
        score = 0
        for r in range(size):
            run_val = mat[r][0]
            run_len = 1
            for c in range(1, size):
                if mat[r][c] == run_val:
                    run_len += 1
                else:
                    if run_len >= 5:
                        score += 3 + (run_len - 5)
                    run_val = mat[r][c]
                    run_len = 1
            if run_len >= 5:
                score += 3 + (run_len - 5)
        for c in range(size):
            run_val = mat[0][c]
            run_len = 1
            for r in range(1, size):
                if mat[r][c] == run_val:
                    run_len += 1
                else:
                    if run_len >= 5:
                        score += 3 + (run_len - 5)
                    run_val = mat[r][c]
                    run_len = 1
            if run_len >= 5:
                score += 3 + (run_len - 5)
        for r in range(size - 1):
            for c in range(size - 1):
                v = mat[r][c]
                if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                    score += 3
        dark_count = sum(sum(row) for row in mat)
        pct = (dark_count * 100) // (size * size)
        score += (abs(pct - 50) // 5) * 10
        return score

    best_mat = None
    best_score = 10**9
    for mask_id in range(8):
        cand = [row[:] for row in grid]
        for r in range(size):
            for c in range(size):
                if not func[r][c] and _mask_bit(mask_id, r, c):
                    cand[r][c] ^= 1
        _apply_format(cand, mask_id)
        sc = _penalty(cand)
        if sc < best_score:
            best_score = sc
            best_mat = cand

    assert best_mat is not None
    return best_mat


def generate_qr_svg(text: str, *, quiet_zone: int = 3) -> str:
    """Render ``text`` as a dark/light-safe scannable inline SVG QR code."""
    matrix = _build_qr_matrix(str(text))
    n = len(matrix)
    qz = max(2, int(quiet_zone))
    vb = n + 2 * qz
    path_cmds: list[str] = []
    for r, row in enumerate(matrix):
        y = r + qz
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                w = c - start
                path_cmds.append(f"M{start + qz} {y}h{w}v1h-{w}z")
            else:
                c += 1
    d_attr = "".join(path_cmds)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {vb} {vb}" '
        f'width="168" height="168" role="img" aria-label="WolfeDen LAN Hub pairing QR code" '
        f'shape-rendering="crispEdges" style="display:block;border-radius:10px;'
        f'border:1px solid var(--border, #d4d4d8);background:#ffffff">'
        f'<rect width="{vb}" height="{vb}" fill="#ffffff"/>'
        f'<path d="{d_attr}" fill="#111111"/>'
        f'</svg>'
    )
