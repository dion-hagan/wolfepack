"""Browser Security Policy Engine (wp-3xg.2 / T1-T6).

Fail-closed policy checks executed before every mediated browser action and
after every navigation/click:
  - T1: Forbidden action / raw CDP / cookie / JS evaluation block
  - T6: SSRF network egress firewall (schemes, credentials, IP literals, DNS)
  - T5: Default-deny per-profile domain allowlist & SSO takeover hops
  - T4: Login / MFA / CAPTCHA / Turnstile auto-pause detector
  - T3: Tier-3 human-only action gate (checkout, payment, account security)
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
from typing import Any, Callable
from urllib.parse import urlsplit
import uuid

try:
    from . import browser_scrubber
except ImportError:  # pragma: no cover - flat sys.path import used by standalone tests
    import browser_scrubber  # type: ignore[no-redef]

__all__ = [
    "CONTROL_PLANE_PORT",
    "FORBIDDEN_ACTIONS",
    "check_url_egress",
    "check_domain_allowlist",
    "detect_auth_or_captcha",
    "classify_tier3_action",
    "BrowserPolicyEngine",
]

BROWSER_TEST_MODE_ENV = "WOLFEPACK_BROWSER_TEST_MODE"
CONTROL_PLANE_PORT = 4100

FORBIDDEN_ACTIONS: frozenset[str] = frozenset(
    {
        "evaluate",
        "eval",
        "js",
        "execute_script",
        "cdp",
        "raw_cdp",
        "get_cookies",
        "getcookies",
        "get_all_cookies",
        "network.getcookies",
        "network.getallcookies",
        "storage.getcookies",
        "document.cookie",
        "localstorage",
        "sessionstorage",
        "indexeddb",
        "addscripttoevaluateonnewdocument",
    }
)

_FORBIDDEN_ACTION_SUBSTRINGS: tuple[str, ...] = (
    "evaluate",
    "cdp",
    "cookie",
    "execute_script",
    "indexeddb",
    "localstorage",
    "sessionstorage",
    "addscripttoevaluateonnewdocument",
)

_FORBIDDEN_ACTION_PREFIXES: tuple[str, ...] = (
    "network.",
    "storage.",
    "runtime.",
    "page.addscript",
)

_ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})

_BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
    }
)

_BLOCKED_V4_NETS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("198.18.0.0/15"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
)

_BLOCKED_V6_NETS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("::/128"),
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("::/96"),
    ipaddress.IPv6Network("100::/64"),
    ipaddress.IPv6Network("fc00::/7"),
    ipaddress.IPv6Network("fe80::/10"),
    ipaddress.IPv6Network("ff00::/8"),
)

_NAT64_NET = ipaddress.IPv6Network("64:ff9b::/96")
_NAT64_LOCAL_NET = ipaddress.IPv6Network("64:ff9b:1::/48")

_HEX_OCT_PART_RE = re.compile(r"^(?:0x[0-9a-f]+|0[0-7]*|[1-9][0-9]*)$", re.IGNORECASE)

# T4: Login / MFA / CAPTCHA markers
_CAPTCHA_URL_MARKERS: tuple[str, ...] = (
    "/captcha",
    "validatecaptcha",
    "/challenge",
    "cdn-cgi/challenge-platform",
    "/recaptcha",
    "/hcaptcha",
    "/turnstile",
    "/arkose",
)
_CAPTCHA_TEXT_MARKERS: tuple[str, ...] = (
    "recaptcha",
    "hcaptcha",
    "cloudflare turnstile",
    "turnstile",
    "arkose",
    "verify you are human",
    "i am not a robot",
    "are you a robot",
    "enter the characters you see",
    "solve the captcha",
    "anti-bot",
    "bot check",
    "captcha",
)

_MFA_URL_MARKERS: tuple[str, ...] = (
    "/mfa",
    "/ap/mfa",
    "/mfa-otp",
    "/otp",
    "/2fa",
    "/two-factor",
    "/totp",
    "/verify-code",
)
_MFA_TEXT_MARKERS: tuple[str, ...] = (
    "one-time-code",
    "one-time password",
    "enter the code",
    "verification code",
    "two-factor",
    "two factor",
    "2-step verification",
    "authenticator",
    "mfa code",
    "otp code",
    "security code",
)

_LOGIN_URL_MARKERS: tuple[str, ...] = (
    "/ap/signin",
    "/signin",
    "/sign-in",
    "/login",
    "/log-in",
    "/auth/login",
    "/account/login",
    "/oauth/authorize",
)
_LOGIN_TEXT_MARKERS: tuple[str, ...] = (
    "input[type=password]",
    'input[type="password"]',
    "input[type='password']",
    "current-password",
    "new-password",
    "enter your password",
    "sign in to your account",
    "forgot password",
)

_SENSITIVE_TYPE_SELECTOR_RE = re.compile(
    r"(?:password|passwd|otp|totp|mfa|one[-_ ]?time[-_ ]?code|cvv|cvc|card[-_ ]?number|ssn)",
    re.IGNORECASE,
)

# T3: Tier-3 checkout / payment / account security classifiers
_TIER3_CHECKOUT_URL_MARKERS: tuple[str, ...] = (
    "/gp/buy",
    "/checkout",
    "/cart/checkout",
    "/buy-now",
    "/order/confirm",
    "/a/addresses",
    "/subscribe",
)
_TIER3_PAYMENT_URL_MARKERS: tuple[str, ...] = (
    "/ap/cnep",
    "/cpe/",
    "/billing",
    "/payment",
    "/payments",
)
_TIER3_ACCOUNT_URL_MARKERS: tuple[str, ...] = (
    "/delete-account",
    "/close-account",
    "/security-settings",
    "/account/security",
    "/change-password",
    "/password",
    "/disable-2fa",
    "/remove-mfa",
)

_TIER3_CHECKOUT_LABELS: tuple[str, ...] = (
    "buy now",
    "place your order",
    "place order",
    "proceed to checkout",
    "complete purchase",
    "confirm order",
    "one click buy",
    "1 click",
    "subscribe",
    "start subscription",
)
_TIER3_PAYMENT_LABELS: tuple[str, ...] = (
    "submit payment",
    "pay now",
    "add payment",
    "add credit card",
    "add card",
    "update payment",
    "save card",
)
_TIER3_ACCOUNT_LABELS: tuple[str, ...] = (
    "delete account",
    "close account",
    "permanently delete",
    "deactivate account",
    "change password",
    "update password",
    "disable 2fa",
    "remove mfa",
    "disable mfa",
    "remove 2fa",
    "turn off two factor",
)

_SLUG_NORMALIZE_RE = re.compile(r"[-_./#:[\]='\"()]+")


def _env_test_mode() -> bool:
    return os.environ.get(BROWSER_TEST_MODE_ENV, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _normalize_host(host: str) -> str:
    return str(host or "").strip().lower().rstrip(".")


def _normalize_domain_list(domains: list[str] | tuple[str, ...] | set[str] | None) -> list[str]:
    if not domains:
        return []
    out: list[str] = []
    for item in domains:
        if not isinstance(item, str):
            continue
        cleaned = _normalize_host(item)
        if cleaned:
            out.append(cleaned)
    return out


def _is_forbidden_action(action: str) -> bool:
    act = str(action or "").strip().lower()
    if act in FORBIDDEN_ACTIONS:
        return True
    if any(act.startswith(prefix) for prefix in _FORBIDDEN_ACTION_PREFIXES):
        return True
    if any(sub in act for sub in _FORBIDDEN_ACTION_SUBSTRINGS):
        return True
    return False


def _parse_int_component(part: str) -> int | None:
    if not _HEX_OCT_PART_RE.match(part):
        return None
    low = part.lower()
    if low.startswith("0x"):
        return int(low, 16)
    if len(low) > 1 and low.startswith("0"):
        return int(low, 8)
    return int(low, 10)


def _parse_ipv4_aton(host: str) -> ipaddress.IPv4Address | None:
    """Pure-Python RFC/POSIX inet_aton parser catching int, hex, octal & short IPv4."""
    parts = host.split(".")
    if not (1 <= len(parts) <= 4):
        return None
    vals: list[int] = []
    for part in parts:
        val = _parse_int_component(part)
        if val is None or val < 0:
            return None
        vals.append(val)
    if len(vals) == 1:
        num = vals[0]
        if num > 0xFFFFFFFF:
            return None
    elif len(vals) == 2:
        if vals[0] > 0xFF or vals[1] > 0xFFFFFF:
            return None
        num = (vals[0] << 24) | vals[1]
    elif len(vals) == 3:
        if vals[0] > 0xFF or vals[1] > 0xFF or vals[2] > 0xFFFF:
            return None
        num = (vals[0] << 24) | (vals[1] << 16) | vals[2]
    else:
        if any(v > 0xFF for v in vals):
            return None
        num = (vals[0] << 24) | (vals[1] << 16) | (vals[2] << 8) | vals[3]
    return ipaddress.IPv4Address(num)


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not host:
        return None
    candidate = host
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        pass
    aton_v4 = _parse_ipv4_aton(candidate)
    if aton_v4 is not None:
        return aton_v4
    try:
        packed = socket.inet_aton(candidate)
        return ipaddress.IPv4Address(packed)
    except OSError:
        return None


def _is_blocked_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return _is_blocked_ip(addr.ipv4_mapped)
        if addr.sixtofour is not None:
            return _is_blocked_ip(addr.sixtofour)
        if addr.teredo is not None:
            server_ip, client_ip = addr.teredo
            if _is_blocked_ip(server_ip) or _is_blocked_ip(client_ip):
                return True
        if addr in _NAT64_NET or addr in _NAT64_LOCAL_NET:
            embedded = ipaddress.IPv4Address(int(addr) & 0xFFFFFFFF)
            return _is_blocked_ip(embedded)
        if any(addr in net for net in _BLOCKED_V6_NETS):
            return True
        return not addr.is_global

    if any(addr in net for net in _BLOCKED_V4_NETS):
        return True
    return not addr.is_global


def _is_loopback_host(host: str, ip_addr: ipaddress.IPv4Address | ipaddress.IPv6Address | None) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    if ip_addr is None:
        return False
    if isinstance(ip_addr, ipaddress.IPv6Address):
        if ip_addr.ipv4_mapped is not None:
            return ip_addr.ipv4_mapped.is_loopback or ip_addr.ipv4_mapped.is_unspecified
        return ip_addr.is_loopback or ip_addr.is_unspecified
    return ip_addr.is_loopback or ip_addr.is_unspecified


def _is_blocked_hostname(host: str) -> bool:
    if host in _BLOCKED_HOSTNAMES:
        return True
    if host.endswith(".localhost") or host.endswith(".internal") or host.endswith(".local"):
        return True
    return False


def _host_matches_pattern(host: str, pattern: str) -> bool:
    h = _normalize_host(host)
    p = _normalize_host(pattern)
    if not h or not p:
        return False
    # Reject bare wildcard "*"
    if p == "*":
        return False
    if p.startswith("*."):
        suffix = p[2:]
        if not suffix or "*" in suffix or "." not in suffix:
            return False
        return h.endswith("." + suffix)
    if "*" in p:
        return False
    return h == p


def _host_in_domains(host: str, domains: list[str]) -> bool:
    return any(_host_matches_pattern(host, pat) for pat in domains)


def _extract_ips_from_resolver_result(raw: Any) -> list[str]:
    ips: list[str] = []
    if raw is None:
        return ips
    for item in raw:
        if isinstance(item, str):
            ips.append(item)
        elif isinstance(item, tuple) and len(item) >= 5 and isinstance(item[4], tuple) and item[4]:
            ips.append(str(item[4][0]))
        elif isinstance(item, tuple) and item and isinstance(item[0], str):
            ips.append(item[0])
    return ips


def check_url_egress(
    url: str,
    *,
    allowed_domains: list[str] | tuple[str, ...] | None = None,
    test_mode: bool | None = None,
    resolver: Callable[..., Any] | None = None,
    _skip_dns: bool = False,
) -> tuple[bool, str, str]:
    """T6 SSRF network egress firewall.

    Returns ``(allowed, error_code, message)``. Fails closed on malformed URLs,
    non-http(s) schemes, embedded credentials, private/loopback/link-local/CGNAT
    IPs (including IPv4-mapped IPv6 and int/hex/octal IPv4), WolfeDen :4100, and
    DNS resolution to internal addresses.
    """
    if not isinstance(url, str):
        return (False, "browser_ssrf_blocked", "URL must be a string")
    raw = url.strip()
    if not raw:
        return (False, "browser_ssrf_blocked", "URL is empty")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return (False, "browser_ssrf_blocked", "URL contains control characters")
    if raw == "about:blank":
        return (True, "", "")

    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        return (False, "browser_ssrf_blocked", f"Malformed URL: {exc}")

    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        return (
            False,
            "browser_ssrf_blocked",
            f"URL scheme '{scheme or 'unknown'}' is blocked",
        )

    if "\\" in parts.netloc:
        return (False, "browser_ssrf_blocked", "Backslash in URL authority is blocked")

    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return (False, "browser_ssrf_blocked", "Embedded URL credentials are forbidden")

    try:
        port = parts.port
    except ValueError:
        return (False, "browser_ssrf_blocked", "Invalid URL port")

    raw_host = parts.hostname or ""
    if "%" in raw_host:
        return (False, "browser_ssrf_blocked", "IPv6 zone identifiers are blocked")
    host = _normalize_host(raw_host)
    if not host:
        return (False, "browser_ssrf_blocked", "URL must include a hostname")

    effective_test_mode = _env_test_mode() if test_mode is None else bool(test_mode)
    norm_allowed = _normalize_domain_list(allowed_domains)
    ip_addr = _parse_ip_literal(host)

    # Always block WolfeDen control plane (:4100) on any loopback address, even in test mode.
    if port == CONTROL_PLANE_PORT and _is_loopback_host(host, ip_addr):
        return (
            False,
            "browser_ssrf_blocked",
            f"Access to WolfeDen control plane port :{CONTROL_PLANE_PORT} is blocked",
        )

    # Hermetic test-mode exception: strictly 127.0.0.1 or localhost (never ::1 / ::ffff:127.0.0.1)
    # and only when explicitly allowed (or no allowlist restriction in test-mode smoke).
    if effective_test_mode and host in ("127.0.0.1", "localhost"):
        if not norm_allowed or _host_in_domains(host, norm_allowed):
            return (True, "", "")
        return (
            False,
            "browser_ssrf_blocked",
            f"Loopback host '{host}' is not allowed for this profile",
        )

    if ip_addr is not None:
        if _is_blocked_ip(ip_addr):
            return (
                False,
                "browser_ssrf_blocked",
                f"Navigation to non-public IP '{ip_addr}' is blocked",
            )
        return (True, "", "")

    if _is_blocked_hostname(host):
        return (
            False,
            "browser_ssrf_blocked",
            f"Navigation to internal hostname '{host}' is blocked",
        )

    if _skip_dns:
        return (True, "", "")

    # DNS resolution check (guards against DNS rebinding to loopback / RFC1918 / metadata)
    lookup_port = port or (443 if scheme == "https" else 80)
    dns_fn = resolver if resolver is not None else socket.getaddrinfo
    try:
        resolved_raw = dns_fn(host, lookup_port, type=socket.SOCK_STREAM) if resolver is None else dns_fn(host)
    except (socket.gaierror, OSError):
        # In hermetic test mode with no injected resolver, allow RFC 2606 .test domains
        # to proceed to the strict domain allowlist check without live DNS.
        if effective_test_mode and resolver is None and host.endswith(".test"):
            return (True, "", "")
        return (
            False,
            "browser_ssrf_blocked",
            f"DNS resolution failed for host '{host}'",
        )

    ips = _extract_ips_from_resolver_result(resolved_raw)
    if not ips:
        return (
            False,
            "browser_ssrf_blocked",
            f"Host '{host}' resolved to no usable addresses",
        )

    for ip_str in ips:
        resolved_ip = _parse_ip_literal(ip_str)
        if resolved_ip is None or _is_blocked_ip(resolved_ip):
            return (
                False,
                "browser_ssrf_blocked",
                f"Host '{host}' resolved to blocked address '{ip_str}'",
            )

    return (True, "", "")


def check_domain_allowlist(
    url: str,
    allowed_domains: list[str] | tuple[str, ...] | None,
    *,
    sso_domains: list[str] | tuple[str, ...] | None = None,
) -> tuple[bool, str, str]:
    """T5 default-deny domain allowlist with SSO takeover handoff detection.

    Returns ``(True, "", "")`` if allowed, ``(True, "takeover_sso", msg)`` for
    allowlisted SSO IdP hops, or ``(False, "browser_domain_denied", msg)``.
    """
    raw = str(url or "").strip()
    if raw == "about:blank":
        return (True, "", "")

    norm_allowed = _normalize_domain_list(allowed_domains)
    norm_sso = _normalize_domain_list(sso_domains)

    if not norm_allowed and not norm_sso:
        return (True, "", "")

    try:
        parts = urlsplit(raw)
    except ValueError:
        return (False, "browser_domain_denied", "Malformed URL cannot match domain allowlist")

    host = _normalize_host(parts.hostname or "")
    if not host:
        return (False, "browser_domain_denied", "URL has no host for domain allowlist check")

    if norm_allowed and _host_in_domains(host, norm_allowed):
        return (True, "", "")

    if norm_sso and _host_in_domains(host, norm_sso):
        return (
            True,
            "takeover_sso",
            f"SSO identity provider '{host}' requires human takeover",
        )

    if not norm_allowed:
        return (True, "", "")

    return (
        False,
        "browser_domain_denied",
        f"Domain '{host}' is not in profile allowlist",
    )


def _flatten_a11y(a11y: Any) -> str:
    if not a11y:
        return ""
    if isinstance(a11y, str):
        return a11y
    parts: list[str] = []
    if isinstance(a11y, dict):
        for k, v in a11y.items():
            kl = str(k).lower()
            if kl in ("value", "password", "secret", "cookie", "token"):
                # Never inspect raw secret values; only inspect structural metadata
                continue
            if isinstance(v, (str, int, float, bool)):
                parts.append(f"{kl}={v}")
            elif isinstance(v, (list, dict)):
                parts.append(_flatten_a11y(v))
    elif isinstance(a11y, (list, tuple)):
        for item in a11y:
            parts.append(_flatten_a11y(item))
    return " ".join(parts)


def detect_auth_or_captcha(
    url: str,
    *,
    title: str = "",
    text: str = "",
    a11y: Any = None,
) -> str | None:
    """T4 detector returning ``'captcha'``, ``'mfa'``, ``'login'``, or ``None``."""
    raw_url = str(url or "").strip().lower()
    path_query = raw_url
    try:
        parts = urlsplit(raw_url)
        path_query = f"{parts.hostname or ''}{parts.path or ''}?{parts.query or ''}".lower()
    except ValueError:
        pass

    combined_text = " ".join(
        part for part in (str(title or ""), str(text or ""), _flatten_a11y(a11y)) if part
    ).lower()

    # Check CAPTCHA first (highest priority, strictly forbidden to solve/bypass)
    if any(m in path_query for m in _CAPTCHA_URL_MARKERS) or any(
        m in combined_text for m in _CAPTCHA_TEXT_MARKERS
    ):
        return "captcha"

    # Check MFA / OTP next
    if any(m in path_query for m in _MFA_URL_MARKERS) or any(
        m in combined_text for m in _MFA_TEXT_MARKERS
    ):
        return "mfa"

    # Check structured a11y nodes for password / one-time-code inputs
    if isinstance(a11y, (list, tuple)):
        for node in a11y:
            if not isinstance(node, dict):
                continue
            ntype = str(node.get("type") or "").strip().lower()
            nac = str(node.get("autocomplete") or "").strip().lower()
            if ntype == "one-time-code" or nac == "one-time-code":
                return "mfa"
            if ntype == "password" or nac in ("current-password", "new-password"):
                return "login"

    # Check login URL & markers
    if any(m in path_query for m in _LOGIN_URL_MARKERS) or any(
        m in combined_text for m in _LOGIN_TEXT_MARKERS
    ):
        return "login"

    return None


def _normalize_label_text(value: str) -> str:
    return " ".join(_SLUG_NORMALIZE_RE.sub(" ", str(value or "").lower()).split())


def _extract_url_path_lower(url: str) -> str:
    try:
        parts = urlsplit(str(url or "").strip())
        return (parts.path or "").lower()
    except ValueError:
        return str(url or "").lower()


def _build_tier3_payload(
    *,
    category: str,
    reason: str,
    title: str,
    message: str,
    url: str,
    action: str,
) -> dict[str, Any]:
    approval_id = f"brwappr_{uuid.uuid4().hex[:12]}"
    return {
        "decision": "pause_approval",
        "tier": 3,
        "category": category,
        "reason": reason,
        "message": message,
        "approval_id": approval_id,
        "action_card": {
            "id": approval_id,
            "tier": "tier3",
            "human_only": True,
            "title": title,
            "summary": message,
            "url_origin_path": browser_scrubber.scrub_url(url),
            "action": action,
            "options": [
                {"label": "Approve once", "value": "approve"},
                {"label": "Take Over Browser", "value": "takeover"},
                {"label": "Deny & Cancel", "value": "deny"},
            ],
        },
    }


def classify_tier3_action(
    url: str,
    action: str,
    params: dict[str, Any] | None = None,
    *,
    denied_scopes: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    """T3 classifier returning a Tier-3 human-only approval payload or ``None``."""
    act = str(action or "").strip().lower()
    p = params if isinstance(params, dict) else {}
    denied = {str(s).strip().lower() for s in (denied_scopes or ()) if isinstance(s, str)}

    effective_url = str(p.get("url") or url or "") if act == "navigate" else str(url or "")
    path_low = _extract_url_path_lower(effective_url)

    # Read-only actions on non-checkout pages are allowed; on explicit checkout/account URLs
    # navigating there pauses immediately before loading.
    target_fragments: list[str] = []
    if act != "navigate":
        for k in ("selector", "role", "name", "label", "aria_label", "target_text", "title"):
            val = p.get(k)
            if isinstance(val, str) and val.strip():
                target_fragments.append(val)
    target_norm = _normalize_label_text(" ".join(target_fragments))

    def _hit_category(category: str, detail: str) -> dict[str, Any]:
        scope_note = f" (scope '{category}' is denied on this profile)" if category in denied else ""
        titles = {
            "checkout": "Approve checkout / purchase action",
            "payment": "Approve payment / billing action",
            "account_security": "Approve account security change",
        }
        return _build_tier3_payload(
            category=category,
            reason=f"tier3_{category}",
            title=titles.get(category, "Approve sensitive browser action"),
            message=f"Sensitive {category.replace('_', ' ')} action blocked ({detail}){scope_note}; human CEO sign-off required.",
            url=effective_url,
            action=act,
        )

    # Check URL markers (always trigger on navigate, or on mutating actions inside those paths)
    if act in ("navigate", "click", "type", "select"):
        if any(m in path_low for m in _TIER3_CHECKOUT_URL_MARKERS):
            return _hit_category("checkout", f"url path '{path_low}'")
        if any(m in path_low for m in _TIER3_PAYMENT_URL_MARKERS):
            return _hit_category("payment", f"url path '{path_low}'")
        if any(m in path_low for m in _TIER3_ACCOUNT_URL_MARKERS):
            return _hit_category("account_security", f"url path '{path_low}'")

    # Check target/selector/label text
    if target_norm:
        for phrase in _TIER3_CHECKOUT_LABELS:
            if phrase in target_norm:
                return _hit_category("checkout", f"target '{phrase}'")
        for phrase in _TIER3_PAYMENT_LABELS:
            if phrase in target_norm:
                return _hit_category("payment", f"target '{phrase}'")
        for phrase in _TIER3_ACCOUNT_LABELS:
            if phrase in target_norm:
                return _hit_category("account_security", f"target '{phrase}'")

    return None


class BrowserPolicyEngine:
    """Unified T1 -> T6 -> T5 -> T4 -> T3 policy orchestrator."""

    def __init__(
        self,
        *,
        test_mode: bool | None = None,
        resolver: Callable[..., Any] | None = None,
        default_sso_domains: list[str] | tuple[str, ...] | None = None,
    ) -> None:
        self._test_mode = test_mode
        self._resolver = resolver
        self._default_sso_domains = _normalize_domain_list(default_sso_domains)

    def _sso_domains_for(self, session_ctx: dict[str, Any]) -> list[str]:
        ctx_sso = _normalize_domain_list(session_ctx.get("sso_domains"))
        if not ctx_sso:
            return list(self._default_sso_domains)
        if not self._default_sso_domains:
            return ctx_sso
        merged = list(self._default_sso_domains)
        for d in ctx_sso:
            if d not in merged:
                merged.append(d)
        return merged

    def check_egress(
        self,
        url: str,
        *,
        allowed_domains: list[str] | tuple[str, ...] | None = None,
        sso_domains: list[str] | tuple[str, ...] | None = None,
    ) -> tuple[bool, str, str]:
        """Combined T6 static SSRF + T5 allowlist (prevents DNS exfil) + T6 DNS check."""
        # Pass 1: static T6 checks (schemes, credentials, IP literals, loopback, :4100) without DNS.
        ok, code, msg = check_url_egress(
            url,
            allowed_domains=allowed_domains,
            test_mode=self._test_mode,
            resolver=lambda _h: [],
            _skip_dns=True,
        )
        if not ok:
            return (False, code, msg)
        # Pass 2: T5 allowlist BEFORE live DNS lookup (blocks DNS exfiltration side-channels).
        dom_ok, dom_code, dom_msg = check_domain_allowlist(
            url,
            allowed_domains,
            sso_domains=sso_domains or self._default_sso_domains,
        )
        if not dom_ok:
            return (False, dom_code, dom_msg)
        # Pass 3: full T6 check including DNS resolution (blocks DNS rebinding).
        return check_url_egress(
            url,
            allowed_domains=allowed_domains,
            test_mode=self._test_mode,
            resolver=self._resolver,
        )

    def evaluate_action(
        self,
        session_ctx: dict[str, Any],
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Evaluate an agent action in strict order: T1 -> T6 -> T5 -> T4 -> T3."""
        act = str(action or "").strip().lower()
        p = params if isinstance(params, dict) else {}
        allowed_domains = session_ctx.get("allowed_domains") or []
        denied_scopes = session_ctx.get("denied_scopes") or []
        sso_domains = self._sso_domains_for(session_ctx)
        current_url = str(session_ctx.get("url") or "about:blank")

        # T1: Forbidden raw CDP / JS evaluation / cookie / storage access
        if _is_forbidden_action(act):
            return {
                "decision": "deny",
                "code": "action_forbidden",
                "message": f"Action '{act}' is strictly forbidden",
                "tier": 1,
            }

        target_url = str(p.get("url") or "") if act == "navigate" else ""

        # T6 (static checks) -> T5 (allowlist before DNS) -> T6 (DNS rebinding check)
        if act == "navigate" or (isinstance(p.get("url"), str) and p.get("url", "").strip()):
            check_target = target_url or str(p.get("url") or "")
            static_ok, static_code, static_msg = check_url_egress(
                check_target,
                allowed_domains=allowed_domains,
                test_mode=self._test_mode,
                _skip_dns=True,
            )
            if not static_ok:
                return {
                    "decision": "deny",
                    "code": static_code,
                    "message": static_msg,
                    "tier": 1,
                }

            # T5: Default-Deny Domain Allowlist & SSO handoff (before DNS lookup to block DNS exfil)
            dom_ok, dom_code, dom_msg = check_domain_allowlist(
                check_target,
                allowed_domains,
                sso_domains=sso_domains,
            )
            if not dom_ok:
                return {
                    "decision": "deny",
                    "code": dom_code,
                    "message": dom_msg,
                    "tier": 1,
                }
            if dom_code == "takeover_sso":
                return {
                    "decision": "takeover",
                    "reason": "login",
                    "message": dom_msg,
                    "tier": 2,
                }

            # T6 DNS resolution check on allowlisted host (blocks DNS rebinding)
            egress_ok, egress_code, egress_msg = check_url_egress(
                check_target,
                allowed_domains=allowed_domains,
                test_mode=self._test_mode,
                resolver=self._resolver,
            )
            if not egress_ok:
                return {
                    "decision": "deny",
                    "code": egress_code,
                    "message": egress_msg,
                    "tier": 1,
                }

        # T4: Pre-flight Login / MFA / CAPTCHA auto-pause
        if act == "navigate" and target_url:
            auth_kind = detect_auth_or_captcha(target_url)
            if auth_kind is not None:
                return {
                    "decision": "takeover",
                    "reason": auth_kind,
                    "message": f"Detected {auth_kind} page; human takeover required",
                    "tier": 2,
                }
        if act == "type":
            sel = str(p.get("selector") or "")
            if _SENSITIVE_TYPE_SELECTOR_RE.search(sel):
                reason = "mfa" if re.search(r"otp|totp|mfa|one[-_ ]?time", sel, re.IGNORECASE) else "login"
                return {
                    "decision": "takeover",
                    "reason": reason,
                    "message": "Agents may not type into password, OTP, or payment fields",
                    "tier": 2,
                }

        # T3: Tier-3 Human-Only Action Classifier
        tier3 = classify_tier3_action(
            current_url,
            act,
            p,
            denied_scopes=denied_scopes,
        )
        if tier3 is not None:
            return tier3

        return {"decision": "allow", "tier": 1}

    def evaluate_post_navigation(
        self,
        session_ctx: dict[str, Any],
        url: str,
        title: str = "",
        text: str = "",
        a11y: Any = None,
    ) -> dict[str, Any]:
        """Re-verify egress/allowlist after redirects and auto-pause on Login/MFA/CAPTCHA."""
        allowed_domains = session_ctx.get("allowed_domains") or []
        sso_domains = self._sso_domains_for(session_ctx)

        static_ok, static_code, static_msg = check_url_egress(
            url,
            allowed_domains=allowed_domains,
            test_mode=self._test_mode,
            _skip_dns=True,
        )
        if not static_ok:
            return {
                "decision": "deny",
                "code": static_code,
                "message": static_msg,
                "tier": 1,
            }

        dom_ok, dom_code, dom_msg = check_domain_allowlist(
            url,
            allowed_domains,
            sso_domains=sso_domains,
        )
        if not dom_ok:
            return {
                "decision": "deny",
                "code": dom_code,
                "message": dom_msg,
                "tier": 1,
            }
        if dom_code == "takeover_sso":
            return {
                "decision": "takeover",
                "reason": "login",
                "message": dom_msg,
                "tier": 2,
            }

        egress_ok, egress_code, egress_msg = check_url_egress(
            url,
            allowed_domains=allowed_domains,
            test_mode=self._test_mode,
            resolver=self._resolver,
        )
        if not egress_ok:
            return {
                "decision": "deny",
                "code": egress_code,
                "message": egress_msg,
                "tier": 1,
            }

        auth_kind = detect_auth_or_captcha(url, title=title, text=text, a11y=a11y)
        if auth_kind is not None:
            return {
                "decision": "takeover",
                "reason": auth_kind,
                "message": f"Detected {auth_kind} page; human takeover required",
                "tier": 2,
            }

        return {"decision": "allow", "tier": 1}
