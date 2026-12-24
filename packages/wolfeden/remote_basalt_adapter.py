#!/usr/bin/env python3
"""Rented-node inference adapter for the $20 RTX 5090 pilot (wp-1j5.7).

This is the **Option B** thin adapter from `docs/specs/rented-5090-inference-pilot-spec.md`
§2.2, locked to the RFC-001 fail-closed contract (see
`docs/specs/inventory/wp-1j5-6-seam-reconciliation.md` seams S1–S10). It is the one
place a Pup's request can leave the machine for a rented GPU, so every guardrail
that protects the egress boundary lives here and **fails closed**:

1. **L7 route allowlist (``G0-R1``, seam S1).** Only ``POST /v1/chat/completions``,
   ``GET /v1/models`` and ``GET /health`` may be dispatched. Any other method/path
   — including the Anthropic surface (``/v1/messages``), which delta **D1** still
   leaves unresolved — is rejected *before* any transport call.
2. **Strict opt-in, default-deny (seam S6/D3).** A project must set
   ``remote_inference_opt_in=True``. Independently of that, ``human_only``
   projects, private commercial repos, and any ``P0``/``security``/``auth``/
   ``billing``/``secret`` workload are **hard-blocked**.
3. **Sticky affinity headers (seam S2/D6).** ``X-WP-Session-Key`` and
   ``X-WP-Prefix-Key`` are derived deterministically from the session/prefix so a
   retry lands on the same remote KV-cache shard.
4. **Pre-egress secret scrubber (``G0-R3``, seam S3/D10).** Outgoing headers and
   message bodies are scanned for API keys, bearer tokens, PEM private keys and
   ``.env`` assignments. The pilot default is ``block`` (fail closed); ``redact``
   is available for tests only. **No secret value is ever logged or returned** —
   findings carry a kind and a count, never the matched text. If the scrubber
   itself cannot run or cannot decide (a crash, or a mode it cannot honour), the
   request fails closed with :class:`ScrubberFailed` and never reaches transport.
5. **Cancellation & caller-owned slot lease (``G0-R5``, seam S5; wp-1j5.10).**
   Dispatch methods take an optional caller-owned slot ``lease=`` (e.g. a
   ``basalt_slots.acquire_slot_detailed(...)["lease"]``); the adapter **borrows**
   it for the request's duration and releases it **exactly once** — on cancel,
   completion or error — with explicit race ownership: the first path to claim
   the release performs it, so there is never a double release and a stale
   cancel (after the request finished) never touches the lease. A live lease
   cannot back two concurrent dispatches (fail closed).
   :meth:`RemoteBasaltAdapter.cancel_request` marks the request cancelled and
   measures slot release from the **cancel invocation**; cancellation is
   **cooperative** — a transport already blocked in a socket read unwinds on its
   own schedule (the mock transport honours it mid-flight). The pilot's NO-GO
   trigger is a slot hang ``> 5s``, so the adapter asserts release ``<= 2.0s``
   from cancel invocation.

Stdlib-only. The adapter never opens a socket itself: it talks to an injected
:class:`Transport` (the default is a stdlib ``urllib`` transport for production,
and tests inject a hermetic mock so no live network call is ever made). The
module never reads ``.env`` or credential files and never logs a secret.
"""
from __future__ import annotations

import dataclasses
import hashlib
import ipaddress
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping, Sequence

import basalt_slots
import fleet_planner

__all__ = [
    "ALLOWED_ROUTES",
    "DEFAULT_SCRUB_MODE",
    "SCRUB_MODES",
    "HARD_BLOCK_WORKLOAD_CLASSES",
    "HEADER_SESSION_KEY",
    "HEADER_PREFIX_KEY",
    "G0_R5_SLOT_RELEASE_BUDGET_S",
    "RemoteBasaltError",
    "RouteNotAllowed",
    "OptInRequired",
    "WorkloadBlocked",
    "SecretDetected",
    "ScrubberFailed",
    "RentedNodeUnavailable",
    "RequestCancelled",
    "RemoteInferencePolicy",
    "SecretFinding",
    "ScanResult",
    "Transport",
    "UrllibTransport",
    "MockTransport",
    "TransportResponse",
    "InFlightRequest",
    "RemoteBasaltAdapter",
    "normalize_route",
    "is_route_allowed",
    "evaluate_remote_egress_policy",
    "scan_for_secrets",
    "scrub_text",
    "sticky_headers",
    "derive_session_key",
    "derive_prefix_key",
    "adapter_enabled",
]

# --- routes (G0-R1, seam S1) --------------------------------------------------

#: The only L7 routes the rented node may be asked to serve. Anything else is a
#: fail-closed rejection. The Anthropic surface is deliberately absent: delta D1
#: (RFC allowlist vs CCR/howl's ``/v1/messages`` dependency) is unresolved, so the
#: adapter refuses to guess.
ALLOWED_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/v1/chat/completions"),
    ("GET", "/v1/models"),
    ("GET", "/health"),
})

HEADER_SESSION_KEY = "X-WP-Session-Key"
HEADER_PREFIX_KEY = "X-WP-Prefix-Key"

#: G0-R5: slot release budget after a cancel; a hang past this is a NO-GO trigger.
G0_R5_SLOT_RELEASE_BUDGET_S = 2.0

#: Pilot default: block on a detected secret (fail closed). ``redact`` is for
#: tests and for a future opt-in relaxation; it still never logs the value.
DEFAULT_SCRUB_MODE = "block"
SCRUB_MODES = ("block", "redact")

#: Workload classes that are hard-blocked regardless of opt-in (spec §2 / @vesper).
HARD_BLOCK_WORKLOAD_CLASSES: frozenset[str] = frozenset({
    "p0", "security", "auth", "billing", "secret", "credentials", "payment", "migration",
})


# --- errors -------------------------------------------------------------------


class RemoteBasaltError(Exception):
    """Base class for every rented-node refusal (all fail closed)."""

    code = "remote_basalt_error"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class RouteNotAllowed(RemoteBasaltError):
    """The method/path is outside the ``G0-R1`` allowlist (seam S1)."""

    code = "route_not_allowed"


class OptInRequired(RemoteBasaltError):
    """The project has not opted in to remote inference (seam S6/D3)."""

    code = "remote_opt_in_required"


class WorkloadBlocked(RemoteBasaltError):
    """A hard-blocked project/workload class (human-only, private, P0/security...)."""

    code = "remote_workload_blocked"


class SecretDetected(RemoteBasaltError):
    """A secret was found in an outgoing payload and ``scrub_mode == "block"`` (G0-R3)."""

    code = "remote_secret_detected"


class ScrubberFailed(RemoteBasaltError):
    """The pre-egress scrubber could not run or could not decide (fail closed).

    G0-R3: a scrubber that crashes, or a mode it cannot honour, refuses the
    request *before* any bytes reach the transport — the request does NOT go out.
    """

    code = "remote_scrub_failed"


class RentedNodeUnavailable(RemoteBasaltError):
    """The rented node is disabled, unhealthy or out of budget (seam S9)."""

    code = "rented_node_unavailable"


class RequestCancelled(RemoteBasaltError):
    """The caller (or a budget breach) aborted the in-flight request (G0-R5)."""

    code = "remote_request_cancelled"


# --- L7 route resolution (G0-R1) ----------------------------------------------


def normalize_route(method: Any, path: Any) -> tuple[str, str]:
    """Normalize ``(method, path)`` for the allowlist check (query/fragment stripped).

    Raises :class:`RouteNotAllowed` for a malformed method or path so a caller
    cannot smuggle a route past the allowlist with odd casing or a query string.
    """
    if not isinstance(method, str) or not method.strip():
        raise RouteNotAllowed("HTTP method is required", code="route_not_allowed")
    if not isinstance(path, str) or not path.strip():
        raise RouteNotAllowed("request path is required", code="route_not_allowed")
    verb = method.strip().upper()
    raw = path.strip()
    # Drop any query/fragment and collapse a trailing slash so ``/v1/models?x=1``
    # and ``/v1/models/`` cannot dodge the allowlist.
    raw = raw.split("#", 1)[0].split("?", 1)[0]
    if not raw.startswith("/"):
        raise RouteNotAllowed(f"path must be absolute: {raw!r}", code="route_not_allowed")
    if raw != "/" and raw.endswith("/"):
        raw = raw.rstrip("/")
    return verb, raw


def is_route_allowed(method: Any, path: Any) -> bool:
    """True when ``(method, path)`` is inside the ``G0-R1`` allowlist (never raises)."""
    try:
        return normalize_route(method, path) in ALLOWED_ROUTES
    except RouteNotAllowed:
        return False


def _assert_route_allowed(method: Any, path: Any) -> tuple[str, str]:
    route = normalize_route(method, path)
    if route not in ALLOWED_ROUTES:
        allowed = ", ".join(f"{m} {p}" for m, p in sorted(ALLOWED_ROUTES))
        raise RouteNotAllowed(
            f"route {route[0]} {route[1]} is not in the G0-R1 allowlist ({allowed})",
            code="route_not_allowed",
        )
    return route


# --- opt-in / workload policy gate (seam S6/D3) -------------------------------


@dataclasses.dataclass(frozen=True)
class RemoteInferencePolicy:
    """The per-request policy inputs the gate evaluates (default-deny everywhere)."""

    remote_inference_opt_in: bool = False
    human_only: bool = False
    private: bool = False
    commercial: bool = False
    workload_class: str = ""
    workload_tags: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "RemoteInferencePolicy":
        """Build a policy from a loose project/workload mapping (tolerant reads)."""
        data = raw if isinstance(raw, Mapping) else {}

        def _flag(key: str, *, fail_closed: bool = False) -> bool:
            # M3: numbers are read like ``basalt_slots._coerce_bool`` (``1``/``0.5``
            # -> True) so a hard-block flag written as an int/float cannot fail
            # open, and an *unreadable* value falls to ``fail_closed``: True for
            # the block flags (a garbled human_only/private/commercial never
            # egresses), False for the opt-in flag (already default-deny).
            # Absent/None/blank stays False so a normal project is never blocked
            # by a missing or empty key.
            value = data.get(key)
            if value is None:
                return False
            if isinstance(value, str) and not value.strip():
                return False
            coerced = basalt_slots._coerce_bool(value)
            if coerced is not None:
                return coerced
            return fail_closed

        tags_raw = data.get("workload_tags") or data.get("tags") or ()
        if isinstance(tags_raw, str):
            tags = tuple(t.strip().lower() for t in tags_raw.split(",") if t.strip())
        elif isinstance(tags_raw, Sequence):
            tags = tuple(str(t).strip().lower() for t in tags_raw if str(t).strip())
        else:
            tags = ()
        return cls(
            remote_inference_opt_in=_flag("remote_inference_opt_in"),
            human_only=_flag("human_only", fail_closed=True),
            private=_flag("private", fail_closed=True) or _flag("is_private", fail_closed=True),
            commercial=_flag("commercial", fail_closed=True) or _flag("is_commercial", fail_closed=True),
            workload_class=str(data.get("workload_class") or data.get("class") or "").strip().lower(),
            workload_tags=tags,
        )


def evaluate_remote_egress_policy(policy: RemoteInferencePolicy | Mapping[str, Any] | None) -> dict[str, Any]:
    """Decide whether a request may egress to the rented node (default deny).

    Returns ``{"allowed": bool, "code": str, "reason": str, "hard_block": bool}``.
    Hard blocks (human-only, private commercial repo, P0/security/auth/billing/
    secret workload) hold **regardless** of opt-in; opt-in alone is insufficient.
    """
    pol = policy if isinstance(policy, RemoteInferencePolicy) else RemoteInferencePolicy.from_mapping(policy)

    if pol.human_only:
        return {
            "allowed": False,
            "code": "human_only_project",
            "reason": "human_only projects never egress to the rented node",
            "hard_block": True,
        }
    if pol.private and pol.commercial:
        return {
            "allowed": False,
            "code": "private_commercial_repo",
            "reason": "private commercial repos never egress to the rented node",
            "hard_block": True,
        }
    blocked_classes = sorted(
        ({pol.workload_class} if pol.workload_class in HARD_BLOCK_WORKLOAD_CLASSES else set())
        | (set(pol.workload_tags) & HARD_BLOCK_WORKLOAD_CLASSES)
    )
    if blocked_classes:
        return {
            "allowed": False,
            "code": "hard_blocked_workload",
            "reason": f"workload class(es) {', '.join(blocked_classes)} are hard-blocked (paid glm-pro tier)",
            "hard_block": True,
        }
    if not pol.remote_inference_opt_in:
        return {
            "allowed": False,
            "code": "opt_in_required",
            "reason": "project has not opted in to remote inference (remote_inference_opt_in=False)",
            "hard_block": False,
        }
    return {"allowed": True, "code": "allowed", "reason": "opted in; no hard block", "hard_block": False}


def adapter_enabled(*, policy: RemoteInferencePolicy | Mapping[str, Any] | None = None, fleet_policy: Mapping[str, Any] | None = None) -> bool:
    """True when the rented node is switched on for this dispatch.

    Requires the fleet policy's ``rented_node_policy`` to be a **known** policy
    other than ``off`` (``fleet_planner.RENTED_NODE_POLICIES``: off/overflow/
    parallel — anything else fails closed, should-fix #4) **and** the per-request
    policy to pass the opt-in gate.
    """
    node_policy = ""
    if isinstance(fleet_policy, Mapping):
        node_policy = str(fleet_policy.get("rented_node_policy") or "").strip().lower()
    if not node_policy:
        node_policy = os.environ.get("WOLFEPACK_RENTED_NODE_POLICY", "").strip().lower() or "off"
    # Should-fix #4: validate against the fleet vocabulary — a typo'd or stale
    # policy must not be read as "something other than off".
    if node_policy not in fleet_planner.RENTED_NODE_POLICIES:
        return False
    if node_policy == "off":
        return False
    return bool(evaluate_remote_egress_policy(policy).get("allowed"))


# --- pre-egress secret scrubber (G0-R3, seam S3/D10) --------------------------

# Each pattern captures a *kind* only; the matched text is never stored. Ordered
# most-specific first so a PEM block is reported as ``private_key`` not ``bearer``.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----", re.IGNORECASE)),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b")),
    ("runpod_key", re.compile(r"\brpa_[A-Za-z0-9]{16,}\b")),
    ("github_token", re.compile(r"\bghp_[A-Za-z0-9]{20,}\b")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}\b")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}", re.IGNORECASE)),
    # ``KEY=value`` style assignments from a .env (uppercase secret-ish names).
    ("env_assignment", re.compile(
        r"(?m)^\s*(?:export\s+)?[A-Z][A-Z0-9_]*(?:API_?KEY|SECRET|TOKEN|PASSWORD|PASSWD|CREDENTIAL)[A-Z0-9_]*\s*=\s*\S+"
    )),
)

_REDACT_PLACEHOLDER = "[REDACTED-SECRET]"


@dataclasses.dataclass(frozen=True)
class SecretFinding:
    """One secret hit — a *kind* and a location, never the matched value."""

    kind: str
    location: str  # e.g. "messages[0].content" or "header:authorization"
    count: int = 1

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "location": self.location, "count": self.count}


@dataclasses.dataclass(frozen=True)
class ScanResult:
    """The scrubber's verdict: the (possibly redacted) payload plus findings."""

    findings: tuple[SecretFinding, ...]
    clean: bool

    def as_dict(self) -> dict[str, Any]:
        return {"clean": self.clean, "findings": [f.as_dict() for f in self.findings]}


def _scan_string(text: str, location: str, findings: list[SecretFinding]) -> bool:
    """Record findings for one string; returns True when anything matched."""
    hit = False
    for kind, pattern in _SECRET_PATTERNS:
        count = len(pattern.findall(text))
        if count:
            findings.append(SecretFinding(kind=kind, location=location, count=count))
            hit = True
    return hit


def scan_for_secrets(payload: Any, *, location: str = "payload") -> ScanResult:
    """Scan a payload (str / mapping / sequence) for secrets. Never stores values."""
    findings: list[SecretFinding] = []

    def _walk(node: Any, where: str) -> None:
        if isinstance(node, str):
            _scan_string(node, where, findings)
        elif isinstance(node, Mapping):
            for key, value in node.items():
                _walk(value, f"{where}.{key}")
        elif isinstance(node, (list, tuple)):
            for idx, value in enumerate(node):
                _walk(value, f"{where}[{idx}]")

    _walk(payload, location)
    return ScanResult(findings=tuple(findings), clean=not findings)


def _redact_string(text: str) -> str:
    out = text
    for _kind, pattern in _SECRET_PATTERNS:
        out = pattern.sub(_REDACT_PLACEHOLDER, out)
    return out


def scrub_text(payload: Any, *, mode: str = DEFAULT_SCRUB_MODE, location: str = "payload") -> tuple[Any, ScanResult]:
    """Scan and (optionally) redact secrets from ``payload`` — fail closed by default.

    ``mode="block"`` (the pilot default) raises :class:`SecretDetected` on any hit.
    ``mode="redact"`` returns a copy with matches replaced by a placeholder. Either
    way the returned :class:`ScanResult` carries kinds/locations only — **never a
    secret value**.
    """
    eff_mode = str(mode or DEFAULT_SCRUB_MODE).strip().lower()
    if eff_mode not in SCRUB_MODES:
        raise ValueError(f"scrub mode must be one of: {', '.join(SCRUB_MODES)}")
    result = scan_for_secrets(payload, location=location)
    if result.clean:
        return payload, result
    if eff_mode == "block":
        kinds = ", ".join(sorted({f.kind for f in result.findings}))
        raise SecretDetected(
            f"pre-egress scrubber blocked {len(result.findings)} secret hit(s) ({kinds})",
            code="remote_secret_detected",
        )

    def _redact(node: Any) -> Any:
        if isinstance(node, str):
            return _redact_string(node)
        if isinstance(node, Mapping):
            return {k: _redact(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_redact(v) for v in node]
        if isinstance(node, tuple):
            return tuple(_redact(v) for v in node)
        return node

    return _redact(payload), result


# --- sticky affinity headers (seam S2/D6) -------------------------------------


def _affinity_key(namespace: str, value: Any) -> str:
    """Deterministic short hash of a session/prefix identity (stable across retries)."""
    text = str(value or "").strip()
    if not text:
        return ""
    digest = hashlib.sha256(f"{namespace}:{text}".encode("utf-8")).hexdigest()
    return f"{namespace}-{digest[:24]}"


def derive_session_key(session_id: Any) -> str:
    """Deterministic ``X-WP-Session-Key`` value for a session id ('' when absent)."""
    return _affinity_key("wp-s", session_id)


def derive_prefix_key(prefix: Any) -> str:
    """Deterministic ``X-WP-Prefix-Key`` value for a prefix identity ('' when absent)."""
    return _affinity_key("wp-p", prefix)


def sticky_headers(*, session_id: Any = None, prefix: Any = None) -> dict[str, str]:
    """Build the sticky affinity headers for a dispatch (omits empty dimensions).

    Determinism matters: the same session/prefix must always produce the same
    header so the provider edge routes the retry to the same KV-cache shard.
    """
    headers: dict[str, str] = {}
    session_key = derive_session_key(session_id)
    if session_key:
        headers[HEADER_SESSION_KEY] = session_key
    prefix_key = derive_prefix_key(prefix)
    if prefix_key:
        headers[HEADER_PREFIX_KEY] = prefix_key
    return headers


# --- transport -----------------------------------------------------------------


@dataclasses.dataclass
class TransportResponse:
    """A minimal transport-neutral HTTP response."""

    status: int
    headers: dict[str, str] = dataclasses.field(default_factory=dict)
    body: str = ""
    error: str = ""

    def json(self) -> Any:
        text = (self.body or "").strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except ValueError:
            return {}


class Transport:
    """The transport contract the adapter depends on (mockable, no sockets of its own)."""

    def send(self, *, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout: float, request_id: str) -> TransportResponse:
        raise NotImplementedError

    def cancel(self, request_id: str) -> bool:
        raise NotImplementedError


#: Should-fix #2: a runaway or hostile response must not be buffered whole —
#: reads are capped at a few MiB; an oversized success body fails the request
#: closed, an oversized error body is truncated.
MAX_RESPONSE_BYTES = 8 * 1024 * 1024


class _RedirectRefusedHandler(urllib.request.HTTPRedirectHandler):
    """M4: refuse every 3xx redirect instead of following it.

    The stock ``HTTPRedirectHandler`` follows 301/302/303/307/308 to **any**
    host — and for 307/308 replays the method and body — which would ship our
    sticky-affinity headers and payload to a redirect target the pilot never
    approved. ``redirect_request`` is the single delegation point all five
    codes use; raising ``HTTPError`` there propagates out of ``opener.open()``
    (``OpenerDirector._call_chain`` does not catch handler exceptions) and
    :meth:`UrllibTransport.send` turns it into a transport error response.
    ``build_opener`` skips the default handler when a subclass instance is
    passed, so exactly one redirect policy is ever installed.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(
            newurl,
            int(code),
            f"redirect refused by remote_basalt_adapter (code {code})",
            headers,
            fp,
        )


class UrllibTransport(Transport):
    """Production transport over stdlib ``urllib``.

    Hermetic tests never open a socket: they inject :class:`MockTransport`, or
    patch ``urllib.request.build_opener`` with a fake opener to exercise the
    redirect/size guards below.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled: set[str] = set()

    def cancel(self, request_id: str) -> bool:
        with self._lock:
            self._cancelled.add(str(request_id))
        return True

    def _is_cancelled(self, request_id: str) -> bool:
        with self._lock:
            return str(request_id) in self._cancelled

    def send(self, *, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout: float, request_id: str) -> TransportResponse:
        if self._is_cancelled(request_id):
            return TransportResponse(status=0, error="cancelled")
        req = urllib.request.Request(url, data=body or None, method=method, headers=dict(headers))
        # M4: an opener whose redirect handler refuses every 3xx.
        opener = urllib.request.build_opener(_RedirectRefusedHandler)
        try:
            with opener.open(req, timeout=timeout) as resp:
                status = getattr(resp, "status", 200)
                # Should-fix #2: read at most cap+1 bytes so an oversized body is
                # detected without being buffered whole.
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    return TransportResponse(
                        status=status,
                        error=f"response exceeds the {MAX_RESPONSE_BYTES}-byte cap",
                    )
                payload = raw.decode("utf-8", errors="replace")
                return TransportResponse(status=status, headers=dict(resp.headers or {}), body=payload)
        except urllib.error.HTTPError as exc:  # pragma: no cover - network path
            try:
                raw = exc.read(MAX_RESPONSE_BYTES + 1) if hasattr(exc, "read") else b""
            except Exception:  # noqa: BLE001 - an unreadable error body must not mask the status
                raw = b""
            payload = raw[:MAX_RESPONSE_BYTES].decode("utf-8", errors="replace")
            return TransportResponse(status=int(getattr(exc, "code", 0) or 0), body=payload, error=str(exc))
        except (urllib.error.URLError, OSError, TimeoutError) as exc:  # pragma: no cover
            return TransportResponse(status=0, error=str(exc))


class MockTransport(Transport):
    """Hermetic transport for tests: records calls and returns canned responses.

    Supports a ``responder`` callable ``(method, url, headers, body) -> TransportResponse``
    and a ``delay_s`` so a test can exercise cancellation mid-flight. **No sockets.**
    """

    def __init__(
        self,
        *,
        responder: Callable[..., TransportResponse] | None = None,
        response: TransportResponse | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []
        self._responder = responder
        self._response = response or TransportResponse(status=200, body='{"ok": true}')
        self._delay_s = float(delay_s)
        self._lock = threading.Lock()
        self._cancel_events: dict[str, threading.Event] = {}

    def cancel(self, request_id: str) -> bool:
        with self._lock:
            self.cancelled.append(str(request_id))
            event = self._cancel_events.get(str(request_id))
        if event is not None:
            event.set()
        return True

    def send(self, *, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout: float, request_id: str) -> TransportResponse:
        with self._lock:
            event = self._cancel_events.setdefault(str(request_id), threading.Event())
            self.calls.append({
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
                "request_id": str(request_id),
            })
        if self._delay_s > 0 and event.wait(self._delay_s):
            return TransportResponse(status=0, error="cancelled")
        if self._responder is not None:
            return self._responder(method=method, url=url, headers=dict(headers), body=body)
        return self._response


# --- in-flight tracking (G0-R5) -----------------------------------------------


@dataclasses.dataclass
class InFlightRequest:
    """One dispatched request: id, node, borrowed lease, cancel event and timing.

    ``lease`` is a **caller-owned** slot lease (anything with a ``release()``
    method, e.g. ``basalt_slots.acquire_slot_detailed(...)["lease"]``) borrowed
    via the ``lease=`` dispatch argument (wp-1j5.10). The adapter releases it
    at most once per request through :meth:`RemoteBasaltAdapter._release_record`.
    ``release_claimed`` / ``release_owner`` record **who owns the release** —
    the first of ``"cancel"``, ``"completed"`` or ``"error"`` to claim it —
    the explicit race-ownership marker.
    """

    request_id: str
    node_id: str
    lease: Any = None
    cancel_event: threading.Event = dataclasses.field(default_factory=threading.Event)
    started_at: float = dataclasses.field(default_factory=time.monotonic)
    released_at: float | None = None
    release_claimed: bool = False
    release_owner: str | None = None

    @property
    def release_latency_s(self) -> float | None:
        """Dispatch->release lifetime (observability only).

        Distinct from the G0-R5 cancel latency reported by
        :meth:`RemoteBasaltAdapter.cancel_request`, which wp-1j5.10 measures
        from the **cancel invocation** instead of ``started_at``.
        """
        if self.released_at is None:
            return None
        return round(self.released_at - self.started_at, 4)


# --- the adapter ---------------------------------------------------------------


def _is_loopback_host(host: str) -> bool:
    """True for ``localhost`` and any IP in the loopback range (127.0.0.0/8, ::1)."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_base_url(base_url: Any) -> str:
    """Should-fix #3: the adapter may only ever talk to an http(s) endpoint.

    Requires an absolute http(s) URL with a host and no userinfo — credentials
    embedded in a URL leak into logs, proxies and redirect targets. Plain
    ``http`` is allowed for loopback only; anything off-machine must be
    ``https``. Returns the normalized URL (trailing slashes stripped).
    """
    text = str(base_url or "").strip()
    if not text:
        raise ValueError("base_url must be an absolute http(s) URL")
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"base_url scheme must be http or https (got {parsed.scheme!r})")
    host = parsed.hostname or ""
    if not host:
        raise ValueError("base_url must include a host")
    if "@" in parsed.netloc:
        raise ValueError("base_url must not carry userinfo (credentials)")
    if parsed.scheme == "http" and not _is_loopback_host(host):
        raise ValueError("base_url must be https for non-loopback hosts (plain http is loopback-only)")
    return text.rstrip("/")


class RemoteBasaltAdapter:
    """A mockable, fail-closed OpenAI-compatible adapter for the rented node.

    Every public dispatch method runs the guardrail chain in order — route
    allowlist -> node enabled -> opt-in/workload gate -> scrub -> sticky headers —
    and only then hands bytes to the transport. A refusal raises a
    :class:`RemoteBasaltError` subclass and never touches the transport.
    """

    def __init__(
        self,
        *,
        base_url: str = "http://127.0.0.1:8085",
        transport: Transport | None = None,
        scrub_mode: str = DEFAULT_SCRUB_MODE,
        timeout_s: float = 30.0,
        fleet_policy: Mapping[str, Any] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        if str(scrub_mode).strip().lower() not in SCRUB_MODES:
            raise ValueError(f"scrub_mode must be one of: {', '.join(SCRUB_MODES)}")
        self.base_url = _validate_base_url(base_url)
        self.transport: Transport = transport if transport is not None else UrllibTransport()
        self.scrub_mode = str(scrub_mode).strip().lower()
        self.timeout_s = float(timeout_s)
        self.fleet_policy = dict(fleet_policy or {})
        self._now = now_fn or time.monotonic
        self._lock = threading.RLock()
        self._inflight: dict[str, InFlightRequest] = {}
        self._counter = 0

    # -- internals ------------------------------------------------------------

    def _next_request_id(self) -> str:
        with self._lock:
            self._counter += 1
            return f"rb-{self._counter:06d}"

    def _url_for(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _guard_route(self, method: str, path: str) -> tuple[str, str]:
        return _assert_route_allowed(method, path)

    def _guard_policy(self, policy: RemoteInferencePolicy | Mapping[str, Any] | None) -> dict[str, Any]:
        verdict = evaluate_remote_egress_policy(policy)
        if not verdict["allowed"]:
            if verdict["hard_block"]:
                raise WorkloadBlocked(verdict["reason"], code=verdict["code"])
            raise OptInRequired(verdict["reason"], code=verdict["code"])
        if not adapter_enabled(policy=policy, fleet_policy=self.fleet_policy):
            raise RentedNodeUnavailable(
                "rented node is off (rented_node_policy=off) or not enabled",
                code="rented_node_unavailable",
            )
        return verdict

    def _scrub_or_fail_closed(self, payload: Any, *, location: str) -> tuple[Any, ScanResult]:
        """Run the scrubber; a scrubber that cannot run or decide fails closed.

        ``SecretDetected`` (block mode) propagates unchanged. Any other failure —
        the scrubber crashing, or a mode it cannot honour — becomes a
        :class:`ScrubberFailed` refusal, so the request never reaches transport.
        """
        try:
            return scrub_text(payload, mode=self.scrub_mode, location=location)
        except SecretDetected:
            raise
        except Exception as exc:  # noqa: BLE001 - every scrubber failure must fail closed
            raise ScrubberFailed(
                "pre-egress scrubber could not run; refusing egress (fail closed)",
                code="remote_scrub_failed",
            ) from exc

    def _guard_secrets(
        self, headers: Mapping[str, str], payload: Any
    ) -> tuple[dict[str, str], Any, ScanResult]:
        """Scrub headers and body; return the **scrubbed copies** plus the verdict.

        M2: the caller must send the scrubbed copies. Scanning a throwaway copy
        and then sending the original would let a ``redact``-mode secret egress
        in a header (or body) even though the scan reported it.
        """
        scrubbed_headers, header_result = self._scrub_or_fail_closed(dict(headers), location="headers")
        scrubbed_payload, body_result = self._scrub_or_fail_closed(payload, location="messages")
        scan = ScanResult(
            findings=header_result.findings + body_result.findings,
            clean=header_result.clean and body_result.clean,
        )
        return scrubbed_headers, scrubbed_payload, scan

    # -- public API -----------------------------------------------------------

    def build_request(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        model: str = "qwen4-35b-a3b",
        policy: RemoteInferencePolicy | Mapping[str, Any] | None = None,
        session_id: Any = None,
        prefix: Any = None,
        extra_headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate + scrub a chat request and return the exact bytes to egress.

        Pure and side-effect-free: the returned dict carries ``method``, ``path``,
        ``url``, ``headers``, ``body`` and the scan result. Raises a
        :class:`RemoteBasaltError` subclass on any guardrail failure.
        """
        method, path = self._guard_route("POST", "/v1/chat/completions")
        self._guard_policy(policy)
        payload: dict[str, Any] = {
            "model": str(model or "").strip() or "qwen4-35b-a3b",
            "messages": [dict(m) for m in (messages or ())],
        }
        for key, value in (params or {}).items():
            payload.setdefault(str(key), value)
        headers: dict[str, str] = {"Content-Type": "application/json", "Accept": "application/json"}
        headers.update(sticky_headers(session_id=session_id, prefix=prefix))
        for key, value in (extra_headers or {}).items():
            headers[str(key)] = str(value)
        # M2: send the SCRUBBED copies — headers and body both. The scan verdict
        # and the bytes that egress now come from the same objects.
        scrubbed_headers, scrubbed_payload, scan = self._guard_secrets(headers, payload)
        body = json.dumps(scrubbed_payload).encode("utf-8")
        return {
            "method": method,
            "path": path,
            "url": self._url_for(path),
            "headers": scrubbed_headers,
            "body": body,
            "scan": scan,
        }

    def chat_completions(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        model: str = "qwen4-35b-a3b",
        policy: RemoteInferencePolicy | Mapping[str, Any] | None = None,
        session_id: Any = None,
        prefix: Any = None,
        extra_headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        lease: Any = None,
    ) -> TransportResponse:
        """Dispatch a chat completion through the full guardrail chain.

        ``lease`` (wp-1j5.10): an optional **caller-owned** slot lease —
        anything with a ``release()`` method, e.g. the lease from
        ``basalt_slots.acquire_slot_detailed(...)``. The adapter borrows it for
        the request's duration and releases it exactly once, on cancel,
        completion or error. Callers that do not pass a lease are unaffected.
        """
        built = self.build_request(
            messages=messages,
            model=model,
            policy=policy,
            session_id=session_id,
            prefix=prefix,
            extra_headers=extra_headers,
            params=params,
        )
        return self._dispatch(built, request_id=request_id, lease=lease)

    def get_models(self, *, policy: RemoteInferencePolicy | Mapping[str, Any] | None = None, request_id: str | None = None, lease: Any = None) -> TransportResponse:
        """``GET /v1/models`` — a read-only allowlisted probe (no message scrub needed).

        Accepts the same optional caller-owned ``lease=`` as
        :meth:`chat_completions` (wp-1j5.10).
        """
        method, path = self._guard_route("GET", "/v1/models")
        self._guard_policy(policy)
        built = {"method": method, "path": path, "url": self._url_for(path), "headers": {"Accept": "application/json"}, "body": b""}
        return self._dispatch(built, request_id=request_id, lease=lease)

    def health(self, *, policy: RemoteInferencePolicy | Mapping[str, Any] | None = None, request_id: str | None = None, lease: Any = None) -> TransportResponse:
        """``GET /health`` — the allowlisted health probe (no policy gate; liveness only).

        Accepts the same optional caller-owned ``lease=`` as
        :meth:`chat_completions` (wp-1j5.10).
        """
        method, path = self._guard_route("GET", "/health")
        built = {"method": method, "path": path, "url": self._url_for(path), "headers": {"Accept": "application/json"}, "body": b""}
        return self._dispatch(built, request_id=request_id, lease=lease)

    def _dispatch(self, built: Mapping[str, Any], *, request_id: str | None, lease: Any = None) -> TransportResponse:
        # Defence in depth: re-assert the allowlist here so no code path can hand
        # a non-allowlisted route to the transport, even by constructing ``built``.
        method, path = _assert_route_allowed(built.get("method"), built.get("path"))
        # Should-fix #1: never trust ``built["url"]`` — re-derive it from the
        # allowlisted (normalized) path and this adapter's validated ``base_url``,
        # so a hand-built dict cannot aim the dispatch at another host.
        url = self._url_for(path)
        rid = str(request_id or self._next_request_id())
        record = InFlightRequest(
            request_id=rid,
            node_id=basalt_slots.NODE_ID_RENTED,
            lease=lease,
            started_at=self._now(),
        )
        # wp-1j5.10: fail closed against two ways a dispatch could strand or
        # double-book a borrowed lease. The in-flight dict is keyed by request
        # id: overwriting a live record would orphan its lease (never released)
        # and misdirect cancels at the wrong request. And one live lease object
        # must not back two concurrent dispatches. Both checks and the insert
        # are one atomic step under the adapter lock.
        owner = "completed"
        with self._lock:
            if rid in self._inflight:
                raise RemoteBasaltError(
                    f"request id {rid} is already in flight",
                    code="remote_request_id_in_use",
                )
            if lease is not None:
                for other in self._inflight.values():
                    if other.lease is lease:
                        raise RemoteBasaltError(
                            f"lease is already borrowed by in-flight request {other.request_id}",
                            code="remote_lease_in_use",
                        )
            self._inflight[rid] = record
        try:
            response = self.transport.send(
                method=method,
                url=url,
                headers=built["headers"],
                body=built["body"],
                timeout=self.timeout_s,
                request_id=rid,
            )
            if record.cancel_event.is_set() or response.error == "cancelled":
                raise RequestCancelled(f"request {rid} was cancelled", code="remote_request_cancelled")
            return response
        except BaseException:
            owner = "error"
            raise
        finally:
            with self._lock:
                self._inflight.pop(rid, None)
            if record.cancel_event.is_set():
                owner = "cancelled"
            # Release the borrowed lease exactly once on completion, error or
            # cancel; a concurrent cancel that claimed the release first makes
            # this a no-op (explicit race ownership, wp-1j5.10).
            self._release_record(record, owner=owner)

    def _release_record(self, record: InFlightRequest, *, owner: str) -> bool:
        """Claim this record's release and perform it **exactly once** (idempotent).

        Race ownership (wp-1j5.10): the cancel, completion and error paths all
        funnel through here. The first caller to claim under :attr:`_lock`
        performs the release and is recorded as ``release_owner``; later
        callers find the claim and no-op, so a borrowed lease is never released
        twice and a stale cancel (after the request finished) never touches it.
        Returns ``True`` when this call claimed the release.
        """
        with self._lock:
            if record.release_claimed:
                return False
            record.release_claimed = True
            record.release_owner = owner
            record.released_at = self._now()
            lease = record.lease
        if lease is not None:
            try:
                lease.release()
            except Exception:  # noqa: BLE001 - a lease release failure must not mask the release path
                pass
        return True

    def cancel_request(self, request_id: str) -> dict[str, Any]:
        """Release an in-flight request's slot and mark it cancelled (cooperative;
        G0-R5: slot release <= 2s **from the cancel invocation**).

        wp-1j5.10 corrected the timing basis: ``release_latency_s`` is the
        elapsed time from this call's entry to release completion — previously
        it was measured from ``started_at``, which conflated the request's
        lifetime with the release latency the pilot budget actually governs.

        Release ownership is explicit: whichever path claims first — this
        cancel, or a concurrent dispatch completion/error — releases the
        borrowed lease exactly once (:meth:`_release_record`); the other path
        no-ops. A cancel that arrives after the request finished finds no
        in-flight record and releases nothing stale.

        Returns ``{"cancelled": bool, "request_id": ..., "release_latency_s": ...,
        "within_budget": bool, "release_claimed": bool}``. ``within_budget`` is
        the pilot's GO/NO-GO signal: a release slower than
        :data:`G0_R5_SLOT_RELEASE_BUDGET_S` (2s) from cancel invocation is a
        NO-GO. ``release_claimed`` reports whether this cancel performed the
        release, or a concurrent completion/error had already claimed it.
        """
        cancel_started_at = self._now()  # G0-R5 timing basis: the cancel invocation.
        rid = str(request_id or "")
        with self._lock:
            record = self._inflight.get(rid)
        if record is None:
            return {"cancelled": False, "request_id": rid, "release_latency_s": None, "within_budget": True, "reason": "not_in_flight", "release_claimed": False}
        record.cancel_event.set()
        try:
            self.transport.cancel(rid)
        except Exception:  # noqa: BLE001 - a transport cancel failure must not mask the release
            pass
        # Release the slot immediately; the transport thread unwinds on its own.
        claimed = self._release_record(record, owner="cancel")
        latency = round(self._now() - cancel_started_at, 4)
        return {
            "cancelled": True,
            "request_id": rid,
            "release_latency_s": latency,
            "within_budget": latency <= G0_R5_SLOT_RELEASE_BUDGET_S,
            "release_claimed": claimed,
        }

    def inflight_request_ids(self) -> list[str]:
        with self._lock:
            return sorted(self._inflight)
