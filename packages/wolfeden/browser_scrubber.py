"""Credential, token, cookie, and PII scrubber for the Browser Broker (wp-3xg.2).

Enforces T2 zero-leakage guarantees across URLs, extracted DOM/accessibility
text, nested payloads, and append-only ``browser-audit.jsonl`` records.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlsplit, urlunsplit

__all__ = [
    "REDACTED_SECRET",
    "SENSITIVE_QUERY_PARAMS",
    "SENSITIVE_DICT_KEYS",
    "scrub_url",
    "scrub_text",
    "scrub_dict",
    "scrub_audit_entry",
]

REDACTED_SECRET = "[REDACTED_SECRET]"
_MAX_RECURSION_DEPTH = 32

SENSITIVE_QUERY_PARAMS: frozenset[str] = frozenset(
    {
        "token",
        "access_token",
        "id_token",
        "refresh_token",
        "session",
        "session_id",
        "sessionid",
        "sid",
        "csrf",
        "csrf_token",
        "xsrf",
        "auth",
        "authorization",
        "key",
        "api_key",
        "apikey",
        "secret",
        "session_secret",
        "client_secret",
        "code",
        "auth_code",
        "state",
        "samlrequest",
        "saml_request",
        "samlresponse",
        "saml_response",
        "otp",
        "totp",
        "mfa",
        "mfa_code",
        "password",
        "passwd",
        "pwd",
        "signature",
        "sig",
        "x_amz_signature",
        "x_amz_security_token",
        "x_amz_credential",
    }
)

SENSITIVE_DICT_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "client_secret",
        "private_key",
        "cookie",
        "cookies",
        "authorization",
        "auth_header",
        "set_cookie",
        "set-cookie",
        "token",
        "access_token",
        "id_token",
        "refresh_token",
        "csrf",
        "csrf_token",
        "api_key",
        "apikey",
        "session_id",
        "sessionid",
        "sid",
        "otp",
        "totp",
        "mfa_code",
        "cvv",
        "cvc",
        "card_number",
        "cc_number",
        "ssn",
        "keystrokes",
        "keystroke",
        "typed_text",
    }
)

_URL_KEY_EXACT: frozenset[str] = frozenset(
    {"url", "url_origin_path", "initial_url", "target_url", "redirect_url", "href", "location"}
)
_BROKER_SESSION_ID_RE = re.compile(r"^brw_[a-f0-9]{4,32}$")
_SENSITIVE_A11Y_TYPES: frozenset[str] = frozenset({"password", "one-time-code"})
_SENSITIVE_A11Y_AUTOCOMPLETE: frozenset[str] = frozenset(
    {"current-password", "new-password", "one-time-code"}
)

_HUMAN_INPUT_REDACT_KEYS: frozenset[str] = frozenset(
    {"text", "key", "value", "input", "keystrokes", "keystroke", "typed_text"}
)

# Header & credential patterns
_SET_COOKIE_RE = re.compile(r"(?im)(\bset-cookie\s*:\s*)[^\r\n]+")
_COOKIE_HDR_RE = re.compile(r"(?im)(?<!set-)(\bcookie\s*:\s*)[^\r\n]+")
_AUTH_HDR_RE = re.compile(
    r"(?im)(\bauthorization\s*:\s*)(?:(bearer|basic|digest|token)\s+)?[^\r\n]+"
)
_BEARER_STANDALONE_RE = re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/=-]{4,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\b")
_USERINFO_URL_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)([^/\s:@?#]+:[^/\s@?#]*@|[^/\s@?#]+@)")
_INLINE_KV_SECRET_RE = re.compile(
    r"(?i)((?:access_?token|id_?token|refresh_?token|session_?id|session_?secret|csrf(?:_?token)?|xsrf(?:_?token)?|"
    r"api_?key|client_?secret|password|passwd|secret|token|auth_?code|mfa_?code|otp|totp|sid|saml_?request|saml_?response)\s*[:=]\s*)"
    r"[^&\s;\"'<>]+"
)
_BARE_SENSITIVE_FRAG_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:access_?token|id_?token|refresh_?token|session_?secret|session_?id|"
    r"client_?secret|auth_?code|mfa_?code|csrf(?:_?token)?|xsrf(?:_?token)?|api_?key|"
    r"saml_?request|saml_?response|password|passwd|secret|token|otp|totp|sid)(?:$|[^a-z0-9])"
)
_NAV_SUMMARY_URL_RE = re.compile(r"^(navigate\s+)(\S+)(.*)$", re.IGNORECASE)

# OTP near label (both "label: 123456" and "123456 is your verification code")
_OTP_LABEL_AFTER_RE = re.compile(
    r"(?i)(\b(?:otp|one[- ]?time(?:[- ]?(?:pass)?code|[- ]?password)?|"
    r"verification[- ]?code|passcode|mfa(?:[- ]?code)?|2fa(?:[- ]?code)?|"
    r"two[- ]?factor(?:[- ]?code)?|security[- ]?code|auth(?:entication)?[- ]?code|totp)"
    r"(?:\s*(?:is|code|:|=|-|–|—|\s)){1,4})(\d{6,8})\b"
)
_OTP_LABEL_BEFORE_RE = re.compile(
    r"(?i)\b(\d{6,8})(\s+(?:is\s+your|is\s+the)\s+"
    r"(?:otp|one[- ]?time(?:[- ]?(?:pass)?code)?|verification[- ]?code|passcode|"
    r"mfa[- ]?code|2fa[- ]?code|security[- ]?code))"
)

# Credit card candidates (13-19 digits, optionally grouped by spaces or hyphens)
_CC_CANDIDATE_RE = re.compile(r"(?<!\d)(\d(?:[ -]?\d){12,18})(?!\d)")
_CC_GROUPED_RE = re.compile(r"^(?:\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{4}|\d{4}[ -]\d{6}[ -]\d{5})$")


def _norm_key(key: str) -> str:
    return key.strip().lower().replace("-", "_")


def _is_sensitive_param(name: str) -> bool:
    raw = name.strip().lower()
    return raw in SENSITIVE_QUERY_PARAMS or _norm_key(raw) in SENSITIVE_QUERY_PARAMS


def _is_sensitive_dict_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    raw = key.strip().lower()
    return raw in SENSITIVE_DICT_KEYS or _norm_key(raw) in SENSITIVE_DICT_KEYS


def _is_url_field_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    low = key.strip().lower()
    return low in _URL_KEY_EXACT or low.endswith("_url")


def _luhn_valid(digits: str) -> bool:
    total = 0
    reverse = digits[::-1]
    for idx, ch in enumerate(reverse):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _cc_replace(match: re.Match[str]) -> str:
    raw = match.group(1)
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) < 13 or len(digits) > 19:
        return raw
    # Reject obviously uniform low-entropy digit runs unless card-grouped
    if len(set(digits)) == 1 and not _CC_GROUPED_RE.match(raw):
        return raw
    if _CC_GROUPED_RE.match(raw) or _luhn_valid(digits):
        return REDACTED_SECRET
    return raw


def _scrub_kv_segment(segment: str, *, is_fragment: bool = False) -> str:
    """Scrub sensitive key=value pairs in a query or fragment string verbatim."""
    if not segment:
        return ""
    if "=" not in segment:
        if is_fragment and (_is_sensitive_param(segment) or _BARE_SENSITIVE_FRAG_RE.search(segment)):
            return REDACTED_SECRET
        return _JWT_RE.sub(REDACTED_SECRET, segment)
    pairs = parse_qsl(segment, keep_blank_values=True)
    if not pairs:
        return segment
    out_parts: list[str] = []
    for k, v in pairs:
        if _is_sensitive_param(k):
            out_parts.append(f"{k}={REDACTED_SECRET}")
        else:
            out_parts.append(f"{k}={_JWT_RE.sub(REDACTED_SECRET, v)}")
    return "&".join(out_parts)


def scrub_url(url: str) -> str:
    """Strip userinfo and redact sensitive query/fragment parameters in a URL."""
    if not isinstance(url, str):
        return str(url) if url is not None else ""
    text = url.strip()
    if not text or text == "about:blank":
        return text
    try:
        parts = urlsplit(text)
    except ValueError:
        return scrub_text(_USERINFO_URL_RE.sub(r"\1", text))

    scheme = (parts.scheme or "").lower()
    if not scheme:
        # Handle relative paths with query/fragment
        path = _JWT_RE.sub(REDACTED_SECRET, parts.path)
        query = _scrub_kv_segment(parts.query)
        fragment = _scrub_kv_segment(parts.fragment, is_fragment=True)
        return urlunsplit(("", "", path, query, fragment))

    if scheme in ("javascript", "data", "vbscript"):
        return f"{scheme}:{REDACTED_SECRET}" if len(text) > len(scheme) + 1 else text

    # Strip embedded userinfo (user:pass@host -> host), including repeated '@' tricks
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[-1]

    path = _JWT_RE.sub(REDACTED_SECRET, parts.path)
    query = _scrub_kv_segment(parts.query)
    fragment = _scrub_kv_segment(parts.fragment, is_fragment=True)
    return urlunsplit((scheme, netloc, path, query, fragment))


def scrub_text(text: str) -> str:
    """Redact cookies, auth headers, bearer tokens, JWTs, cards, and OTP codes."""
    if not isinstance(text, str):
        return str(text) if text is not None else ""
    if not text:
        return ""

    out = text
    out = _SET_COOKIE_RE.sub(rf"\1{REDACTED_SECRET}", out)
    out = _COOKIE_HDR_RE.sub(rf"\1{REDACTED_SECRET}", out)

    def _auth_replace(m: re.Match[str]) -> str:
        prefix = m.group(1)
        scheme = m.group(2)
        if scheme:
            return f"{prefix}{scheme} {REDACTED_SECRET}"
        return f"{prefix}{REDACTED_SECRET}"

    out = _AUTH_HDR_RE.sub(_auth_replace, out)
    out = _BEARER_STANDALONE_RE.sub(rf"\1{REDACTED_SECRET}", out)
    out = _JWT_RE.sub(REDACTED_SECRET, out)
    out = _USERINFO_URL_RE.sub(r"\1", out)
    out = _INLINE_KV_SECRET_RE.sub(rf"\1{REDACTED_SECRET}", out)
    out = _OTP_LABEL_AFTER_RE.sub(rf"\1{REDACTED_SECRET}", out)
    out = _OTP_LABEL_BEFORE_RE.sub(rf"{REDACTED_SECRET}\2", out)
    out = _CC_CANDIDATE_RE.sub(_cc_replace, out)
    return out


def _scrub_value(obj: Any, depth: int) -> Any:
    if depth > _MAX_RECURSION_DEPTH:
        return REDACTED_SECRET
    if isinstance(obj, str):
        return scrub_text(obj)
    if isinstance(obj, (int, float, bool)) or obj is None:
        return obj
    if isinstance(obj, dict):
        ntype = str(obj.get("type") or "").strip().lower()
        nac = str(obj.get("autocomplete") or "").strip().lower()
        is_sensitive_node = (
            ntype in _SENSITIVE_A11Y_TYPES
            or nac in _SENSITIVE_A11Y_AUTOCOMPLETE
            or nac.startswith("cc-")
        )
        clean: dict[Any, Any] = {}
        for k, v in obj.items():
            low_k = k.strip().lower() if isinstance(k, str) else ""
            if is_sensitive_node and low_k == "value":
                clean[k] = REDACTED_SECRET
            elif _is_sensitive_dict_key(k):
                clean[k] = REDACTED_SECRET
            elif _is_url_field_key(k) and isinstance(v, str):
                clean[k] = scrub_text(scrub_url(v))
            else:
                clean[k] = _scrub_value(v, depth + 1)
        return clean
    if isinstance(obj, list):
        return [_scrub_value(item, depth + 1) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_scrub_value(item, depth + 1) for item in obj)
    if isinstance(obj, set):
        return {_scrub_value(item, depth + 1) for item in obj}
    return scrub_text(str(obj))


def scrub_dict(obj: Any) -> Any:
    """Recursively scrub strings and redact sensitive dict keys."""
    return _scrub_value(obj, 0)


def scrub_audit_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Scrub an audit log record so zero credentials or keystrokes persist."""
    if not isinstance(entry, dict):
        return {"redacted": True, "value": REDACTED_SECRET}

    is_human_input = str(entry.get("event") or "").strip().lower() == "human_input"
    clean: dict[str, Any] = {}
    for k, v in entry.items():
        low = k.strip().lower() if isinstance(k, str) else ""
        if low == "session_id" and (v == "" or (isinstance(v, str) and _BROKER_SESSION_ID_RE.match(v))):
            clean[k] = v
        elif _is_sensitive_dict_key(k):
            clean[k] = REDACTED_SECRET
        elif is_human_input and low in _HUMAN_INPUT_REDACT_KEYS:
            clean[k] = REDACTED_SECRET
        elif _is_url_field_key(k) and isinstance(v, str):
            clean[k] = scrub_text(scrub_url(v))
        elif low == "target_summary" and isinstance(v, str):
            m = _NAV_SUMMARY_URL_RE.match(v)
            if m:
                clean[k] = scrub_text(f"{m.group(1)}{scrub_url(m.group(2))}{m.group(3)}")
            else:
                clean[k] = scrub_text(v)
        else:
            clean[k] = _scrub_value(v, 1)

    clean["redacted"] = True
    return clean
