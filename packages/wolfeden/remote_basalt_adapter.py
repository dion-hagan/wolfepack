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
   from cancel invocation. **Stale-cancel fix (wp-1j5.10):** once a request's
   transport call has finished its in-flight record is *terminal* — a cancel
   answering it returns ``not_in_flight`` and fires **nothing** at the transport,
   so a later dispatch that reuses the request id can never be cancelled by a
   mark meant for the previous generation. The liveness recheck and the
   transport cancel are one atomic step under the adapter lock. **Terminal-
   cleanup window fix (wp-1j5.10 owner correction):** a transport arms its cancel
   mark **only while a send for that id is in flight**, so a cancel landing in
   the narrow window between ``send`` returning (mark swept) and the record
   being marked terminal is a no-op and can never leave a stale mark to poison a
   reused id. A cancel that lands between registration and ``send`` is still
   honoured: the record's ``cancel_event`` is set and the dispatch unwinds as
   cancelled at its post-send check, so a short-circuited transport call is the
   cooperative-cancel case — never a poisoned reused id.
6. **Trusted post-scrub credential injection (wp-1j5.10).** Authentication is
   injected at the **final dispatch gate** — after the route re-assertion, the
   scrub and the policy checks — and only from an injected, project-scoped
   :class:`TrustedCredentialResolver`; the adapter never reads credential
   storage, keyrings or ``.env`` itself. A live-transport dispatch fails closed
   without a resolver credential, a caller-supplied auth header is refused,
   extra headers must fit the strict :data:`ALLOWED_EXTRA_HEADERS` allowlist,
   and only a fingerprint — never the token — is ever recorded. **Default-off:**
   with no resolver wired and a hermetic transport the adapter stays inert,
   exactly as before.

Stdlib-only. The adapter never opens a socket itself: it talks to an injected
:class:`Transport` (the default is a stdlib ``urllib`` transport for production,
and tests inject a hermetic mock so no live network call is ever made). The
module never reads ``.env`` or credential files and never logs a secret — a
credential reaches the wire only through the injected resolver (wp-1j5.10).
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
    "CredentialRequired",
    "CredentialUnavailable",
    "CredentialMismatch",
    "HeaderNotAllowed",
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
    "TrustedCredential",
    "TrustedCredentialResolver",
    "credential_fingerprint",
    "CREDENTIAL_HEADER",
    "CREDENTIAL_SCHEME",
    "ALLOWED_EXTRA_HEADERS",
    "AUTH_HEADER_DENY",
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


class CredentialRequired(RemoteBasaltError):
    """A dispatch that must carry a trusted credential cannot get one (fail closed).

    wp-1j5.10: a live-transport dispatch with no resolver wired, or a
    trusted-auth dispatch with no project scope, refuses before transport.
    """

    code = "remote_credential_required"


class CredentialUnavailable(RemoteBasaltError):
    """The trusted resolver produced no usable credential (fail closed).

    The resolver returned ``None``, an unusable value, or raised — the adapter
    refuses the dispatch and never carries the resolver's exception text
    forward (it may contain the secret).
    """

    code = "remote_credential_unavailable"


class CredentialMismatch(RemoteBasaltError):
    """The resolver's credential is scoped to a different project than the request.

    Injecting project A's credential into project B's dispatch would leak
    authorisation across projects, so an unverifiable or wrong-project
    credential refuses fail closed.
    """

    code = "remote_credential_mismatch"


class HeaderNotAllowed(RemoteBasaltError):
    """A caller-supplied header violates the trusted-auth header policy.

    While trusted auth governs the dispatch, auth-shaped names (the deny list)
    are refused outright and every other extra header must fit the strict
    :data:`ALLOWED_EXTRA_HEADERS` allowlist. The message carries the header
    *name* only — never its value.
    """

    code = "remote_header_not_allowed"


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
    #: Project identity for the trusted-credential scope (wp-1j5.10). Not a gate
    #: input: it never changes the egress verdict — it only tells the trusted
    #: resolver which project's credential this dispatch is authorised to carry.
    project_id: str = ""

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
            project_id=str(data.get("project_id") or "").strip(),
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

    wp-1j5.10 truth table — one conservative parser
    (:func:`fleet_planner.normalize_rented_node_policy`) for every value:

    - the fleet-policy mapping's ``rented_node_policy`` speaks when the key is
      **present** — any value decides, *including an explicit ``None``*. A valid
      string (any case/whitespace) or the documented boolean alias turns the
      node on; a blank, typo'd, wrong-typed or ``None`` value reads as ``off``
      and the gate closes (should-fix #4). This is the *same presence test* the
      capacity surface uses (``basalt_slots._apply``): a present key is a
      statement, so an explicit null can never be mistaken for silence and fall
      through to the env that might re-enable it;
    - ``WOLFEPACK_RENTED_NODE_POLICY`` is consulted only when the fleet-policy
      key is **truly absent**; a blank or garbled env value reads as ``off``;
    - an unset policy reads as ``off`` (default deny).

    Conservative gate difference (wp-1j5.10 owner correction, documented): the
    dispatch gate is **fleet-authoritative** — a present fleet key (``off``,
    ``None`` or invalid) closes the gate and the env is never consulted, so an
    explicit fleet "off" can never be bypassed by the env. The capacity surface
    (``basalt_slots.read_rented_basalt_cap_config``) instead layers env as the
    *highest* precedence, so a valid env value can open slots over a fleet
    "off". They differ on purpose: the gate is the egress boundary and errs
    closed, the capacity surface manages slot accounting under the documented
    env-highest chain. Both behaviours are pinned by tests.
    """
    node_policy: str | None = None
    if isinstance(fleet_policy, Mapping) and "rented_node_policy" in fleet_policy:
        # Present key -> the fleet surface is speaking. Same presence test the
        # capacity surface uses: an explicit ``None``/garbled value is a
        # statement the shared parser reads as "off" (fail closed), never
        # silence that defers to the env.
        node_policy = fleet_planner.normalize_rented_node_policy(fleet_policy["rented_node_policy"])
    if node_policy is None:
        # Truly absent key: the fleet surface is silent, so the env fallback
        # decides, and an absent/blank/garbled env value normalizes to "off".
        node_policy = fleet_planner.normalize_rented_node_policy(os.environ.get("WOLFEPACK_RENTED_NODE_POLICY"))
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


# --- trusted post-scrub credential injection (wp-1j5.10) -----------------------

#: The one header the trusted resolver may authorise, and the fixed scheme it
#: uses. Deliberately not configurable: a provider-specific auth scheme is a
#: provider-catalog concern, which this milestone explicitly does not wire.
CREDENTIAL_HEADER = "Authorization"
CREDENTIAL_SCHEME = "Bearer"

#: Strict allowlist for caller-supplied ``extra_headers`` — enforced whenever
#: trusted auth governs the dispatch (a resolver is wired, or the transport is
#: live). Deliberately tiny and documented: organisation/routing headers a
#: caller may legitimately set on an OpenAI-compatible node. Everything else
#: fails closed — including the auth-shaped names in :data:`AUTH_HEADER_DENY`
#: and the adapter-owned ``X-WP-*`` affinity keys (those are derived from the
#: session/prefix arguments, never caller-set). The adapter-required headers
#: (``Content-Type``, ``Accept``, the sticky keys) and the injected credential
#: are set by the adapter itself and are never filtered.
ALLOWED_EXTRA_HEADERS: frozenset[str] = frozenset({
    "OpenAI-Organization",
    "OpenAI-Project",
})

#: Header names a caller may never supply while trusted auth governs the
#: dispatch: auth comes only from the trusted resolver, so a caller-supplied
#: value could only be an override. Matched case-insensitively (HTTP header
#: names are). A refusal never echoes the header's *value*.
AUTH_HEADER_DENY: frozenset[str] = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "x-api-key",
    "x-auth-token",
})

# Canonical spelling for allowlisted names, so two casings of the same header
# collapse to one entry instead of duplicating on the wire.
_EXTRA_HEADER_CANONICAL: dict[str, str] = {name.lower(): name for name in ALLOWED_EXTRA_HEADERS}


def _has_illegal_header_chars(value: Any) -> bool:
    """True when ``value`` carries CR, LF, NUL, DEL or any other control char.

    Security pre-review 023941 (wp-1j5.10): an HTTP field value carries no
    control characters (RFC 7230 field-content); a CR or LF inside a value
    would let a caller split headers or smuggle a second request past every
    upstream guard (CRLF/header injection). The same invariant is checked on
    every path that builds a wire value: trusted-mode extra-header values,
    every outbound header at the final dispatch gate, and resolver tokens.
    Obs-text (0x80-0xFF) stays legal — only 0x00-0x1F and 0x7F are refused.
    """
    return any(ch <= "\x1f" or ch == "\x7f" for ch in str(value))


@dataclasses.dataclass(frozen=True)
class TrustedCredential:
    """A project-scoped credential handed back by the trusted resolver.

    ``token`` is a **secret**: the adapter injects it into the request at final
    dispatch and records only :func:`credential_fingerprint` — never the value
    — in in-flight metadata, errors or anything else observable.
    """

    project_id: str
    token: str


class TrustedCredentialResolver:
    """The trusted, project-scoped credential lookup the adapter calls at dispatch.

    Interface contract (wp-1j5.10):

    - ``resolve(project_id)`` returns the credential authorised for that
      project: a :class:`TrustedCredential`, a mapping with ``project_id`` and
      ``token`` keys, or ``None`` — which fails the dispatch closed.
    - The **adapter never reads credential storage, keyrings or ``.env``**
      itself; the trusted host owns the lookup and injects this resolver. A
      plain callable ``(project_id) -> credential`` is accepted wherever an
      instance is.
    - Raising is allowed: the adapter fails closed and never logs, chains or
      re-raises the resolver's exception text — a resolver error may carry the
      very secret it was fetching.
    """

    def resolve(self, project_id: str) -> TrustedCredential | Mapping[str, Any] | None:
        raise NotImplementedError


def _coerce_resolver(resolver: Any) -> Callable[[str], Any] | None:
    """Normalise the injected resolver to a callable; ``None`` stays ``None``.

    Accepts a :class:`TrustedCredentialResolver` (or subclass) instance, any
    object with a callable ``resolve`` attribute, or a bare callable. Anything
    else is a construction-time ``ValueError`` — the adapter fails fast rather
    than discovering a broken resolver mid-dispatch.
    """
    if resolver is None:
        return None
    method = getattr(resolver, "resolve", None)
    if callable(method):
        return method
    if callable(resolver):
        return resolver
    raise ValueError(
        "credential_resolver must be a TrustedCredentialResolver instance, an object "
        "with a resolve(project_id) method, or a plain callable"
    )


def credential_fingerprint(token: Any) -> str:
    """A stable, non-reversible fingerprint of a credential token (metadata only).

    ``sha256:<first 16 hex chars>``. Safe to record, log or return: it never
    reveals the token, and the same token always fingerprints identically so a
    retry can be correlated without exposing the secret (fingerprint-only
    metadata, wp-1j5.10).
    """
    digest = hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()
    return f"sha256:{digest[:16]}"


def _validated_credential(raw: Any, *, project_id: str) -> tuple[str, str]:
    """Normalise a resolver result to ``(header_value, fingerprint)`` — fail closed.

    Accepts a :class:`TrustedCredential` or a loose mapping (house tolerant
    reads). The credential must declare the project it is scoped to, matching
    the requesting project exactly (post-strip, case-sensitive): an
    unverifiable or wrong-project credential is never injected. The token must
    be a non-empty string free of CR/LF and control characters (the same
    header-injection invariant as every wire value, security pre-review
    023941); surrounding whitespace is normalised away before injection and
    fingerprinting. No error message ever carries the token.
    """
    if raw is None:
        raise CredentialUnavailable(
            "trusted resolver returned no credential for the project (fail closed)",
            code="remote_credential_unavailable",
        )
    if isinstance(raw, TrustedCredential):
        cred_project: Any = raw.project_id
        token: Any = raw.token
    elif isinstance(raw, Mapping):
        cred_project, token = raw.get("project_id"), raw.get("token")
    else:
        raise CredentialUnavailable(
            "trusted resolver returned an unusable credential "
            "(expected TrustedCredential or a mapping with project_id/token)",
            code="remote_credential_unavailable",
        )
    cred_project = str(cred_project or "").strip()
    if cred_project != project_id:
        raise CredentialMismatch(
            f"credential project scope {cred_project or '(none)'!r} does not match "
            f"the request's project {project_id!r}",
            code="remote_credential_mismatch",
        )
    if not isinstance(token, str) or not token.strip():
        raise CredentialUnavailable(
            "trusted credential carries no token value (fail closed)",
            code="remote_credential_unavailable",
        )
    token = token.strip()
    if _has_illegal_header_chars(token):
        # Same header-injection invariant as every wire value: a token carrying
        # CR/LF or control characters would split headers at the transport.
        # Fail closed; the message never carries the token.
        raise CredentialUnavailable(
            "trusted credential carries an unusable token value (fail closed)",
            code="remote_credential_unavailable",
        )
    return f"{CREDENTIAL_SCHEME} {token}", credential_fingerprint(token)


def _resolve_trusted_credential(resolver: Callable[[str], Any], *, project_id: Any) -> tuple[str, str]:
    """Call the trusted resolver for ``project_id`` and validate its credential.

    Every failure fails closed with a message that carries no secret: a missing
    project scope, a resolver that raises (its exception is dropped, never
    chained, because it may contain the token), or an unusable/mismatched
    credential.
    """
    project = str(project_id or "").strip()
    if not project:
        raise CredentialRequired(
            "trusted credential injection is project-scoped; the dispatch carries no project id",
            code="remote_credential_required",
        )
    try:
        raw = resolver(project)
    except Exception:  # noqa: BLE001 - the resolver's error text may carry the secret
        raise CredentialUnavailable(
            "trusted credential resolver failed; refusing egress (fail closed)",
            code="remote_credential_unavailable",
        ) from None
    return _validated_credential(raw, project_id=project)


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

    #: True only for transports that open real sockets (production). Mock and
    #: hermetic test transports keep the default ``False``; a live dispatch
    #: requires a trusted credential (wp-1j5.10), an inert one does not.
    is_live: bool = False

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

    #: This transport talks to the network — a dispatch through it requires a
    #: trusted credential (wp-1j5.10, fail closed).
    is_live: bool = True

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cancelled: set[str] = set()
        #: Request ids with a ``send`` currently in flight (wp-1j5.10 owner
        #: correction): ``cancel`` arms only for these, so a cancel that lands
        #: with no send in flight can never leave a stale mark to poison a
        #: later dispatch that reuses the id.
        self._active: set[str] = set()

    def cancel(self, request_id: str) -> bool:
        rid = str(request_id)
        with self._lock:
            # wp-1j5.10 owner correction: arm the mark **only while a send for
            # this id is in flight**. A cancel that lands with no send in flight
            # — the bounded terminal-cleanup window after ``send`` returned but
            # before the adapter marks the record terminal, or before the
            # dispatch starts — is a no-op: it must not leave a stale mark that
            # poisons a reused request id. Cancellation is cooperative here (a
            # socket read already under way unwinds on its own schedule); the
            # mark only ever gates a *future* send, so arming it for a finished
            # request would be strictly harmful.
            if rid in self._active:
                self._cancelled.add(rid)
        return True

    def send(self, *, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout: float, request_id: str) -> TransportResponse:
        rid = str(request_id)
        # Terminal cleanup (wp-1j5.10): this send registers itself active so a
        # concurrent cancel can arm a mark for it, and the finally below removes
        # it and sweeps any mark — so no mark can outlive the request it was
        # meant for and poison a later dispatch that reuses the same id. (The
        # mark cannot interrupt a socket read already under way — cancellation
        # here is cooperative, like the adapter's.)
        with self._lock:
            self._active.add(rid)
            # Defensive backstop: with active-only arming a mark is always swept
            # by the send it was armed for, so this entry check should never
            # fire; it guarantees a reused id still starts clean if one ever did.
            cancelled = rid in self._cancelled
            if cancelled:
                self._cancelled.discard(rid)
        if cancelled:
            with self._lock:
                self._active.discard(rid)
            return TransportResponse(status=0, error="cancelled")
        req = urllib.request.Request(url, data=body or None, method=method, headers=dict(headers))
        # M4: an opener whose redirect handler refuses every 3xx.
        opener = urllib.request.build_opener(_RedirectRefusedHandler)
        try:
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
        finally:
            with self._lock:
                self._active.discard(rid)
                self._cancelled.discard(rid)


class MockTransport(Transport):
    """Hermetic transport for tests: records calls and returns canned responses.

    Supports a ``responder`` callable ``(method, url, headers, body) -> TransportResponse``
    and a ``delay_s`` so a test can exercise cancellation mid-flight. **No sockets.**
    """

    #: Hermetic by construction: never opens a socket, never requires a credential.
    is_live: bool = False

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
        #: Request ids with a ``send`` currently in flight (wp-1j5.10 owner
        #: correction): ``cancel`` arms only for these.
        self._active: set[str] = set()

    def cancel(self, request_id: str) -> bool:
        rid = str(request_id)
        with self._lock:
            self.cancelled.append(rid)
            # wp-1j5.10 owner correction: arm the event **only while a send for
            # this id is in flight**. A cancel with no send in flight — the
            # bounded terminal-cleanup window after send() returned, or before
            # the dispatch starts — is a no-op, so it can never leave a stale
            # (set) event to poison a later dispatch that reuses the id. An
            # in-flight send is registered active before it waits, so the event
            # it waits on always exists here.
            if rid in self._active:
                event = self._cancel_events.get(rid)
                if event is not None:
                    event.set()
        return True

    def send(self, *, method: str, url: str, headers: Mapping[str, str], body: bytes, timeout: float, request_id: str) -> TransportResponse:
        rid = str(request_id)
        with self._lock:
            # Register active *before* waiting so a concurrent cancel arms this
            # send's event (wp-1j5.10 owner correction).
            self._active.add(rid)
            event = self._cancel_events.setdefault(rid, threading.Event())
            self.calls.append({
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
                "request_id": rid,
            })
        try:
            if self._delay_s > 0 and event.wait(self._delay_s):
                return TransportResponse(status=0, error="cancelled")
            if self._responder is not None:
                return self._responder(method=method, url=url, headers=dict(headers), body=body)
            return self._response
        finally:
            # Terminal cleanup (wp-1j5.10): once this dispatch is done, neither
            # its cancel event nor its active registration may survive — a later
            # dispatch that reuses the request id would otherwise inherit an
            # event (possibly already set by a stale cancel) and be cancelled
            # for the wrong generation. Dropping the id from ``_active`` here is
            # what makes a cancel arriving *after* this point a no-op (owner
            # correction), closing the terminal-cleanup poisoning window.
            with self._lock:
                self._active.discard(rid)
                self._cancel_events.pop(rid, None)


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
    #: Fingerprint (never the token) of the trusted credential injected for this
    #: dispatch when trusted auth governed it (wp-1j5.10). Observability only.
    credential_fingerprint: str | None = None
    cancel_event: threading.Event = dataclasses.field(default_factory=threading.Event)
    started_at: float = dataclasses.field(default_factory=time.monotonic)
    released_at: float | None = None
    release_claimed: bool = False
    release_owner: str | None = None
    #: True once the transport call has finished (returned or raised) — set
    #: under the adapter lock, before the record leaves the in-flight dict.
    #: A cancel that reaches a terminal record is answered ``not_in_flight``
    #: and must **not** fire ``transport.cancel`` at the request id: a later
    #: dispatch may already have reused that id, and a stale transport cancel
    #: would land on the wrong request (wp-1j5.10: stale cancel vs reused id).
    terminal: bool = False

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
    and only then, at the final dispatch gate, injects the trusted credential
    (wp-1j5.10) before handing bytes to the transport. A refusal raises a
    :class:`RemoteBasaltError` subclass and never touches the transport. With no
    resolver wired and a hermetic transport the credential step stays inert.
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
        credential_resolver: "TrustedCredentialResolver | Callable[[str], Any] | None" = None,
    ) -> None:
        if str(scrub_mode).strip().lower() not in SCRUB_MODES:
            raise ValueError(f"scrub_mode must be one of: {', '.join(SCRUB_MODES)}")
        self.base_url = _validate_base_url(base_url)
        self.transport: Transport = transport if transport is not None else UrllibTransport()
        self.scrub_mode = str(scrub_mode).strip().lower()
        self.timeout_s = float(timeout_s)
        self.fleet_policy = dict(fleet_policy or {})
        self._now = now_fn or time.monotonic
        # wp-1j5.10: default-off. ``None`` keeps the adapter inert (the
        # pre-trusted-auth behaviour); a resolver — instance, ``resolve``-bearing
        # object or plain callable — switches trusted auth on for this adapter.
        self._credential_resolver = _coerce_resolver(credential_resolver)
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

    def _trusted_auth_active(self) -> bool:
        """True when trusted auth governs the dispatch (wp-1j5.10).

        Active means a trusted resolver is wired **or** the transport is live:
        a live-transport dispatch can never egress without a resolver credential
        (fail closed), and while active the strict extra-header allowlist is
        enforced. With neither, the adapter stays inert — the pre-wp-1j5.10
        behaviour, byte for byte.
        """
        return self._credential_resolver is not None or bool(getattr(self.transport, "is_live", False))

    def _filter_extra_headers(self, extra: Mapping[str, str] | None) -> dict[str, str]:
        """Apply the strict extra-header policy while trusted auth is active.

        Auth-shaped names (:data:`AUTH_HEADER_DENY`) are refused outright —
        auth comes only from the trusted resolver — and every other name must
        fit :data:`ALLOWED_EXTRA_HEADERS`, injected under its canonical
        spelling. An allowlisted name whose *value* carries CR/LF or other
        control characters is refused too (security pre-review 023941: the
        header-injection invariant on every wire value). Every refusal carries
        the header *name* only, never its value.
        """
        filtered: dict[str, str] = {}
        for key, value in (extra or {}).items():
            name = str(key).strip()
            if name.lower() in AUTH_HEADER_DENY:
                raise HeaderNotAllowed(
                    f"header {name!r} is auth-shaped; while trusted auth governs "
                    f"the dispatch it comes only from the trusted resolver",
                    code="remote_header_not_allowed",
                )
            canonical = _EXTRA_HEADER_CANONICAL.get(name.lower())
            if canonical is None:
                allowed = ", ".join(sorted(ALLOWED_EXTRA_HEADERS))
                raise HeaderNotAllowed(
                    f"header {name!r} is outside the strict extra-header allowlist ({allowed})",
                    code="remote_header_not_allowed",
                )
            text = str(value)
            if _has_illegal_header_chars(text):
                raise HeaderNotAllowed(
                    f"header {canonical!r} carries an illegal value (CR/LF or control "
                    f"characters); refusing egress (fail closed)",
                    code="remote_header_not_allowed",
                )
            filtered[canonical] = text
        return filtered

    def _finalize_auth_headers(
        self, built: Mapping[str, Any], *, project_id: Any
    ) -> tuple[dict[str, str], str | None]:
        """Final dispatch gate: post-scrub trusted credential injection (wp-1j5.10).

        Runs after the route re-assertion and the scrub/policy checks, on the
        way to the transport:

        - inert mode (no resolver, hermetic transport): the built headers pass
          through unchanged — the pre-wp-1j5.10 behaviour.
        - trusted mode: a caller-supplied auth-shaped header in ``built`` is
          refused (defence in depth for hand-built dicts), and so is **any**
          outbound value carrying CR/LF or control characters (security
          pre-review 023941 — the header-injection invariant, enforced at the
          last point before the transport). The credential is resolved from
          the trusted resolver — the **only** source of ``Authorization`` —
          and injected. Returns ``(headers, fingerprint)``; the fingerprint
          is the only credential-derived metadata, never the token. Refusals
          carry the header *name* only, never its value.
        """
        headers = dict(built.get("headers") or {})
        if not self._trusted_auth_active():
            return headers, None
        for name, value in list(headers.items()):
            if str(name).strip().lower() in AUTH_HEADER_DENY:
                raise HeaderNotAllowed(
                    f"header {str(name).strip()!r} is caller-supplied auth; the "
                    f"injected credential is the only authorised source",
                    code="remote_header_not_allowed",
                )
            if _has_illegal_header_chars(value):
                raise HeaderNotAllowed(
                    f"header {str(name).strip()!r} carries an illegal value (CR/LF or "
                    f"control characters); refusing egress (fail closed)",
                    code="remote_header_not_allowed",
                )
        resolver = self._credential_resolver
        if resolver is None:
            raise CredentialRequired(
                "live transport dispatch requires a trusted credential resolver (fail closed)",
                code="remote_credential_required",
            )
        value, fingerprint = _resolve_trusted_credential(resolver, project_id=project_id)
        headers[CREDENTIAL_HEADER] = value
        return headers, fingerprint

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

        wp-1j5.10: while trusted auth governs the dispatch (a resolver is wired
        or the transport is live), caller-supplied ``extra_headers`` must fit the
        strict :data:`ALLOWED_EXTRA_HEADERS` allowlist — and the credential
        itself is injected at final dispatch, so the headers returned here never
        carry it.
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
        if self._trusted_auth_active():
            # wp-1j5.10: strict extra-header policy while trusted auth is active.
            headers.update(self._filter_extra_headers(extra_headers))
        else:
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

        wp-1j5.10 trusted auth: ``policy``'s ``project_id`` scopes the
        credential the trusted resolver may inject at final dispatch. With a
        resolver wired (or a live transport), a dispatch without a project id,
        or without a resolver credential, fails closed — and a credential
        failure happens before the in-flight record exists, so it never
        touches the borrowed lease.
        """
        pol = policy if isinstance(policy, RemoteInferencePolicy) else RemoteInferencePolicy.from_mapping(policy)
        built = self.build_request(
            messages=messages,
            model=model,
            policy=pol,
            session_id=session_id,
            prefix=prefix,
            extra_headers=extra_headers,
            params=params,
        )
        # wp-1j5.10: the project scope rides into the final dispatch gate, where
        # the trusted resolver injects this project's credential (fail closed).
        return self._dispatch(built, request_id=request_id, lease=lease, project_id=pol.project_id)

    def get_models(self, *, policy: RemoteInferencePolicy | Mapping[str, Any] | None = None, request_id: str | None = None, lease: Any = None) -> TransportResponse:
        """``GET /v1/models`` — a read-only allowlisted probe (no message scrub needed).

        Accepts the same optional caller-owned ``lease=`` as
        :meth:`chat_completions` (wp-1j5.10). ``policy``'s ``project_id`` scopes
        the trusted credential injected at final dispatch (wp-1j5.10).
        """
        method, path = self._guard_route("GET", "/v1/models")
        pol = policy if isinstance(policy, RemoteInferencePolicy) else RemoteInferencePolicy.from_mapping(policy)
        self._guard_policy(pol)
        built = {"method": method, "path": path, "url": self._url_for(path), "headers": {"Accept": "application/json"}, "body": b""}
        return self._dispatch(built, request_id=request_id, lease=lease, project_id=pol.project_id)

    def health(self, *, policy: RemoteInferencePolicy | Mapping[str, Any] | None = None, request_id: str | None = None, lease: Any = None) -> TransportResponse:
        """``GET /health`` — the allowlisted health probe (no policy gate; liveness only).

        Accepts the same optional caller-owned ``lease=`` as
        :meth:`chat_completions` (wp-1j5.10). ``policy`` never gates this probe;
        it is read only for the trusted-credential project scope (wp-1j5.10).
        """
        method, path = self._guard_route("GET", "/health")
        pol = policy if isinstance(policy, RemoteInferencePolicy) else RemoteInferencePolicy.from_mapping(policy)
        built = {"method": method, "path": path, "url": self._url_for(path), "headers": {"Accept": "application/json"}, "body": b""}
        return self._dispatch(built, request_id=request_id, lease=lease, project_id=pol.project_id)

    def _dispatch(self, built: Mapping[str, Any], *, request_id: str | None, lease: Any = None, project_id: Any = "") -> TransportResponse:
        # Defence in depth: re-assert the allowlist here so no code path can hand
        # a non-allowlisted route to the transport, even by constructing ``built``.
        method, path = _assert_route_allowed(built.get("method"), built.get("path"))
        # Should-fix #1: never trust ``built["url"]`` — re-derive it from the
        # allowlisted (normalized) path and this adapter's validated ``base_url``,
        # so a hand-built dict cannot aim the dispatch at another host.
        url = self._url_for(path)
        # wp-1j5.10 trusted auth: the final gate — post-scrub, post-policy,
        # post-route-recheck credential injection from the trusted resolver
        # only. It runs *before* the in-flight record is registered, so a
        # credential failure never borrows, strands or releases the caller's
        # lease; the merged cancel-lease semantics are untouched.
        headers, fingerprint = self._finalize_auth_headers(built, project_id=project_id)
        rid = str(request_id or self._next_request_id())
        record = InFlightRequest(
            request_id=rid,
            node_id=basalt_slots.NODE_ID_RENTED,
            lease=lease,
            credential_fingerprint=fingerprint,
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
            try:
                response = self.transport.send(
                    method=method,
                    url=url,
                    headers=headers,
                    body=built["body"],
                    timeout=self.timeout_s,
                    request_id=rid,
                )
            finally:
                # Terminal cleanup marker (wp-1j5.10): the transport call is over,
                # so a concurrent cancel must no longer fire ``transport.cancel``
                # at this request id — a later dispatch may already have reused
                # it. Set under the lock, so a cancel can never observe a record
                # whose send has finished as still live.
                with self._lock:
                    record.terminal = True
            if record.cancel_event.is_set() or response.error == "cancelled":
                raise RequestCancelled(f"request {rid} was cancelled", code="remote_request_cancelled")
            return response
        except BaseException:
            owner = "error"
            raise
        finally:
            with self._lock:
                record.terminal = True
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

        wp-1j5.10 stale-cancel fix: a record whose transport call has already
        finished is **terminal** even while its row is still in the in-flight
        dict — a cancel answering it fires nothing at the transport, because a
        later dispatch may already have reused the request id and a stale
        ``transport.cancel`` would land on the wrong request. The liveness
        recheck and the transport cancel are one atomic step under the adapter
        lock, so a dispatch cannot finish and re-use the id in between.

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
            # wp-1j5.10 stale-cancel fix: a record whose transport call has
            # finished is terminal even while its row is still in the dict —
            # answering it and firing ``transport.cancel`` at the id would land
            # a stale cancel on whatever dispatch reuses the id next. Terminal
            # (or absent) reads as ``not_in_flight``: nothing to release,
            # nothing to fire at the transport.
            if record is None or record.terminal:
                return {"cancelled": False, "request_id": rid, "release_latency_s": None, "within_budget": True, "reason": "not_in_flight", "release_claimed": False}
            record.cancel_event.set()
            # The liveness recheck above and this transport cancel are one
            # atomic step under the adapter lock: a dispatch cannot finish (and
            # a later dispatch reuse the id) between the two. Transports here
            # are hermetic/in-memory by contract — a blocking ``cancel``
            # implementation would stall dispatch registration, so provider
            # hooks stay out of this slice.
            try:
                self.transport.cancel(rid)
            except Exception:  # noqa: BLE001 - a transport cancel failure must not mask the release
                pass
        # Release outside the lock — the lease is caller code and must not be
        # invoked under the adapter lock. ``_release_record`` claims the release
        # under the lock itself, so a concurrent completion/error that claimed
        # first makes this a no-op (exactly-once ownership preserved).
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
