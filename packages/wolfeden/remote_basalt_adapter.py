#!/usr/bin/env python3
"""Rented-node inference adapter for the $20 RTX 5090 pilot (wp-1j5.7).

This is the **Option B** thin adapter from `docs/specs/rented-5090-inference-pilot-spec.md`
§2.2, locked to the RFC-001 fail-closed contract (see
`docs/specs/inventory/wp-1j5-6-seam-reconciliation.md` seams S1–S10). It is the one
place a Pup's request can leave the machine for a rented GPU, so every guardrail
that protects the egress boundary lives here and **fails closed**:

1. **L7 route allowlist (``G0-R1``, seam S1; RFC-001 v1.1 D1 §7.1).** Only the
   exact five-route set may be dispatched: ``POST /v1/chat/completions``,
   ``POST /v1/messages``, ``POST /v1/messages/count_tokens``, ``GET /v1/models``
   and ``GET /health``. Any other method/path — ``/v1/messages/batches``,
   ``/v1/files``, ``/v1/complete``, ``/v1/completions``, ``/v1/embeddings``,
   ``/tokenize``, ``/admin``, ``/metrics``, path traversal, query smuggling — is
   rejected *before* any transport call. The two Anthropic routes are admitted
   **only** under the fail-closed clamps of item 7; a bare route match is never
   sufficient.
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
7. **Route payload clamps (RFC-001 v1.1 §2.2.3 / §7.1, D1).** Every admitted
   route carries fail-closed payload clamps, re-asserted on the final body bytes
   at the dispatch gate so a hand-built request cannot smuggle past them:
   ``POST /v1/chat/completions`` clamps ``max_tokens`` to an explicit integer in
   ``1..16,384`` and enforces ``n == 1`` (strict integer handling — a boolean is
   never a count); ``POST /v1/messages`` requires an explicit integer
   ``max_tokens`` in ``1..16,384``, bounds ``thinking.budget_tokens`` below
   ``max_tokens``, allowlists the top-level fields (unknown control fields such
   as ``mcp_servers``/``container``/``service_tier`` are refused), and rejects
   server-executed tool types, every ``file_id`` reference and any ``source``
   that is not an object of an explicitly allowed type
   (:data:`ALLOWED_SOURCE_TYPES`) carrying no ``url`` key — a bare-string URL
   source and a base64 source with a ``url`` key are both refused on both
   Anthropic routes (zero server-side execution; G0-R2 SSRF immunity);
   ``POST /v1/messages/count_tokens`` is read-only — its field allowlist
   excludes every generation key (``max_tokens``, ``stream``, sampling) — with
   the same structural rejections and a 4 MiB body cap (8 MiB on the other two
   POST routes, 0 B on the GET probes). Both Anthropic routes run the
   recursive G0-R3 scrub across ``system``, nested message content blocks,
   ``tools[*]`` and ``metadata``, pin ``anthropic-version`` to ``2023-06-01``,
   default-deny ``anthropic-beta`` except passive inference-safe tokens, keep
   caller-supplied ``x-api-key`` in :data:`AUTH_HEADER_DENY`, never let a
   caller override the adapter-derived ``X-WP-*`` sticky keys (D6), and enforce
   the strict header allowlist at the dispatch gate in **both** modes — a
   hand-built request cannot widen the outbound header set on the Anthropic
   surface (the chat routes keep their pre-wp-1j5.10 inert-mode behaviour).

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
    "PayloadTooLarge",
    "PayloadClampViolation",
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
    "ROUTE_MAX_BODY_BYTES",
    "MAX_TOKENS_CEILING",
    "ANTHROPIC_VERSION_HEADER",
    "ANTHROPIC_BETA_HEADER",
    "ANTHROPIC_PINNED_VERSION",
    "ANTHROPIC_SAFE_BETA_TOKENS",
    "MESSAGES_TOP_LEVEL_FIELDS",
    "COUNT_TOKENS_TOP_LEVEL_FIELDS",
    "COUNT_TOKENS_GENERATION_KEYS",
    "SERVER_EXECUTED_TOOL_PREFIXES",
    "SERVER_EXECUTED_TOOL_TYPES",
    "ALLOWED_SOURCE_TYPES",
]

# --- routes (G0-R1, seam S1) --------------------------------------------------

#: The only L7 routes the rented node may be asked to serve — the exact
#: five-route set of ``G0-R1`` (RFC-001 v1.1 §7.1, D1 APPROVED). Anything else
#: is a fail-closed rejection: the near-miss Anthropic paths (``/v1/messages/
#: batches``, ``/v1/files``, ``/v1/complete``, ``/v1/completions``),
#: ``/v1/embeddings``, ``/tokenize``, ``/admin``, ``/metrics`` and traversal.
#: The two Anthropic routes are admitted **only** under the fail-closed payload
#: and header clamps enforced by :meth:`RemoteBasaltAdapter.build_messages_request`
#: / :meth:`RemoteBasaltAdapter.build_count_tokens_request` and re-asserted on
#: the final body bytes in :meth:`RemoteBasaltAdapter._dispatch`.
ALLOWED_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("POST", "/v1/chat/completions"),
    ("POST", "/v1/messages"),
    ("POST", "/v1/messages/count_tokens"),
    ("GET", "/v1/models"),
    ("GET", "/health"),
})

#: Per-route maximum request body in bytes (RFC-001 v1.1 §7.1 canonical
#: five-route matrix). The GET probes carry 0 bytes; an oversized body is a
#: fail-closed :class:`PayloadTooLarge` refusal before transport. The response
#: ceiling (``<= 8 MiB`` on the POST routes) is the global :data:`MAX_RESPONSE_BYTES`
#: enforced by :class:`UrllibTransport`.
ROUTE_MAX_BODY_BYTES: dict[tuple[str, str], int] = {
    ("POST", "/v1/chat/completions"): 8 * 1024 * 1024,
    ("POST", "/v1/messages"): 8 * 1024 * 1024,
    ("POST", "/v1/messages/count_tokens"): 4 * 1024 * 1024,
    ("GET", "/v1/models"): 0,
    ("GET", "/health"): 0,
}

#: Node-policy default ``max_tokens`` ceiling (RFC-001 v1.1 §7.1): the OpenAI
#: route clamps ``max_tokens`` to it ("default ``<= 16,384`` per turn") and the
#: Anthropic routes require an explicit integer ``1 <= max_tokens <= 16,384``.
#: Exceeding the cap fails closed — it is never silently lowered.
MAX_TOKENS_CEILING = 16384

#: Anthropic header boundary (D1 §7.1). ``anthropic-version`` is strictly
#: allowlisted at the pinned version — the adapter injects the pin itself and a
#: caller-supplied matching value is a no-op. ``anthropic-beta`` is
#: default-denied: only the passive inference-safe tokens below may ever be
#: sent; the ``mcp-client-*``, ``files-api-*``, ``code-execution-*``,
#: ``computer-use-*`` and ``message-batches-*`` families are never permitted.
#: Caller-supplied ``x-api-key`` stays in :data:`AUTH_HEADER_DENY` — auth is
#: injected only by the trusted post-scrub resolver (wp-1j5.10).
ANTHROPIC_VERSION_HEADER = "anthropic-version"
ANTHROPIC_BETA_HEADER = "anthropic-beta"
ANTHROPIC_PINNED_VERSION = "2023-06-01"
ANTHROPIC_SAFE_BETA_TOKENS: frozenset[str] = frozenset({
    "prompt-caching-2024-07-31",
    "interleaved-thinking-2025-05-14",
})

#: Server-executed / built-in tool and content-block families rejected on the
#: Anthropic routes (D1 §7.1): zero server-side execution exists in Basalt/vLLM,
#: so only client function-calling tools (``type`` omitted or ``"custom"``) are
#: permitted as passive text schemas.
SERVER_EXECUTED_TOOL_PREFIXES: tuple[str, ...] = (
    "web_search", "web_fetch", "code_execution", "computer_", "bash_", "text_editor_",
)
SERVER_EXECUTED_TOOL_TYPES: frozenset[str] = frozenset({"server_tool_use"})

#: Media-source types explicitly allowed on the Anthropic routes
#: (security-review fix, wp-1j5.10; G0-R2 SSRF immunity). Any ``source`` in a
#: content block must be an object whose ``type`` is one of these and must
#: carry **no** ``url`` key: a bare-string source (e.g. a plain URL string)
#: fails closed, and so does an otherwise-allowed base64 source that also
#: carries a ``url`` key. ``"base64"`` is the only inline, zero-fetch type —
#: Basalt/vLLM has no server-side fetch, and the remote ``url`` source family
#: (added in later API versions than the pinned one) is never permitted.
ALLOWED_SOURCE_TYPES: frozenset[str] = frozenset({"base64"})

#: Top-level field allowlists (D1 §7.1) — fail closed on unknown control fields
#: (``mcp_servers``, ``container``, ``service_tier`` and anything else), and on
#: every generation key for the read-only count route.
MESSAGES_TOP_LEVEL_FIELDS: frozenset[str] = frozenset({
    "model", "messages", "system", "max_tokens", "stream", "temperature",
    "top_p", "top_k", "stop_sequences", "tools", "tool_choice", "thinking", "metadata",
})
COUNT_TOKENS_TOP_LEVEL_FIELDS: frozenset[str] = frozenset({
    "model", "messages", "system", "tools", "tool_choice", "thinking",
})
COUNT_TOKENS_GENERATION_KEYS: frozenset[str] = frozenset({
    "max_tokens", "stream", "temperature", "top_p", "top_k", "stop_sequences",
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

# --- LAN compute ($0) spillover & circuit-breaker (wp-1j5.13, wp-pi2.2) -------
#
# wp-pi2.2 removed the hard ``<= 2`` cap: each node's operator-configured
# ``max_slots`` is honoured, clamped to 1..16 (parity with wp-pi2.1's
# ``remote_nodes_routes.MIN_LAN_SLOTS`` / ``MAX_LAN_SLOTS_CAP``). Multi-node
# selection is least-loaded: ``(priority desc, active/max ratio, active, id)``.

LAN_MIN_SLOTS = 1
LAN_MAX_SLOTS_CAP = 16
LAN_DEFAULT_MAX_SLOTS = 2
LAN_DEFAULT_PROBE_TIMEOUT_S = 2.0
LAN_CIRCUIT_FAILURE_THRESHOLD = 2
LAN_CIRCUIT_COOLDOWN_S = 60.0
#: wp-pi2.2 dynamic model discovery: ``GET /v1/models`` ids are cached per node.
LAN_MODELS_CACHE_TTL_S = 300.0
_LAN_MODELS_CACHE: dict[str, tuple[float, list[str]]] = {}
_LAN_MODELS_CACHE_LOCK = threading.Lock()
_LAN_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
#: wp-pi2.2 security review: the strict safe-model charset for discovered
#: ``/v1/models`` ids (parity with providers._SAFE_MODEL_ID_RE and the Go
#: runner's lanSafeModelRe). Use ``fullmatch`` — Python's ``$`` also matches
#: before a trailing newline, which a match would happily accept.
_LAN_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/+-]{0,127}$")
_LAN_BLOCKED_KEYWORD_RE = re.compile(
    r"(?i)\b(?:p0|security|oauth|auth|billing|payment|stripe|secrets?|credentials?|cve|rbac|tier[-_ ]?3|migration)\b"
)
_LAN_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[^\s,;\"']+")
_LAN_CIRCUIT_LOCK = threading.Lock()
_LAN_CIRCUIT_STATE: dict[str, dict[str, Any]] = {}


def redact_token_value(text: Any, token: str | None = None) -> str:
    """Redact any bearer token or literal secret value from logs/error text."""
    out = str(text or "")
    if token:
        tok = str(token).strip()
        if tok:
            out = out.replace(tok, "[REDACTED-SECRET]")
    out = _LAN_BEARER_RE.sub(r"\1[REDACTED-SECRET]", out)
    return out


def is_lan_compute_workload_blocked(
    *,
    role: str = "",
    label: str = "",
    priority: str = "",
    workload_class: str = "",
) -> tuple[bool, str]:
    """Return ``(blocked, reason)`` if a task is forbidden on ``lan_compute``.

    Blocks P0, security, auth/oauth, billing/payment/stripe, secret/credential,
    CVE, RBAC, migration, and tier-3 tasks.
    """
    wl = str(workload_class or "").strip().lower()
    if wl and wl in HARD_BLOCK_WORKLOAD_CLASSES:
        return True, f"workload_class={wl}"
    prio = str(priority or "").strip().lower()
    if prio == "p0":
        return True, "priority=p0"
    for field_name, raw in (
        ("workload_class", workload_class),
        ("priority", priority),
        ("label", label),
        ("role", role),
    ):
        text = str(raw or "").strip()
        if not text:
            continue
        m = _LAN_BLOCKED_KEYWORD_RE.search(text)
        if m:
            return True, f"{field_name}:{m.group(0).lower()}"
    return False, ""


def reset_lan_circuit_breaker(node_id: str | None = None) -> None:
    """Clear circuit-breaker state for one LAN node (or all nodes)."""
    with _LAN_CIRCUIT_LOCK:
        if node_id is None:
            _LAN_CIRCUIT_STATE.clear()
        else:
            _LAN_CIRCUIT_STATE.pop(str(node_id).strip().lower(), None)


def is_lan_circuit_open(
    node_id: str,
    *,
    now: float | None = None,
) -> bool:
    """Return True if ``node_id`` is inside its failure cooldown window."""
    nid = str(node_id or "").strip().lower()
    ts = time.monotonic() if now is None else float(now)
    with _LAN_CIRCUIT_LOCK:
        entry = _LAN_CIRCUIT_STATE.get(nid)
        if not entry:
            return False
        open_until = float(entry.get("open_until") or 0.0)
        if open_until > ts:
            return True
        if open_until and open_until <= ts:
            entry["open_until"] = 0.0
            entry["failures"] = 0
        return False


def record_lan_node_success(node_id: str) -> None:
    """Reset consecutive failure count after a healthy LAN probe or dispatch."""
    nid = str(node_id or "").strip().lower()
    with _LAN_CIRCUIT_LOCK:
        _LAN_CIRCUIT_STATE[nid] = {"failures": 0, "open_until": 0.0}


def record_lan_node_failure(
    node_id: str,
    *,
    now: float | None = None,
    failure_threshold: int = LAN_CIRCUIT_FAILURE_THRESHOLD,
    cooldown_s: float = LAN_CIRCUIT_COOLDOWN_S,
) -> bool:
    """Record a probe/dispatch failure; returns True when the circuit opens."""
    nid = str(node_id or "").strip().lower()
    ts = time.monotonic() if now is None else float(now)
    thresh = max(1, int(failure_threshold))
    cool = max(0.0, float(cooldown_s))
    with _LAN_CIRCUIT_LOCK:
        entry = _LAN_CIRCUIT_STATE.setdefault(nid, {"failures": 0, "open_until": 0.0})
        failures = int(entry.get("failures") or 0) + 1
        entry["failures"] = failures
        if failures >= thresh:
            entry["open_until"] = ts + cool
            return True
        return False


def probe_lan_node_health(
    base_url: str,
    *,
    auth_token: str | None = None,
    timeout_s: float = LAN_DEFAULT_PROBE_TIMEOUT_S,
    allowed_hosts: Sequence[str] = (),
) -> tuple[bool, str]:
    """Fast SSRF-validated health probe (``GET /health``) for a ``lan_compute`` node."""
    try:
        root = _validate_base_url(
            base_url,
            allow_private_lan=True,
            allowed_hosts=allowed_hosts,
        )
    except ValueError as exc:
        return False, redact_token_value(exc, auth_token)

    try:
        eff_timeout = float(timeout_s)
    except (TypeError, ValueError):
        eff_timeout = LAN_DEFAULT_PROBE_TIMEOUT_S
    eff_timeout = max(0.1, min(eff_timeout, LAN_DEFAULT_PROBE_TIMEOUT_S))

    headers = {"Accept": "application/json"}
    tok = str(auth_token or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"

    opener = urllib.request.build_opener(_RedirectRefusedHandler)
    last_err = "health probe failed"
    for path in ("/health", "/v1/models"):
        req = urllib.request.Request(f"{root}{path}", method="GET", headers=headers)
        try:
            with opener.open(req, timeout=eff_timeout) as resp:
                status = getattr(resp, "status", 200)
                if 200 <= status < 300:
                    return True, ""
                last_err = f"HTTP {status}"
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            try:
                exc.close()
            except Exception:  # noqa: BLE001
                pass
            if 300 <= code < 400:
                return False, f"http_redirect_refused ({code})"
            last_err = f"HTTP {code}"
            if code == 404 and path == "/health":
                continue
            return False, redact_token_value(last_err, tok)
        except Exception as exc:  # noqa: BLE001
            return False, redact_token_value(str(exc), tok)
    return False, redact_token_value(last_err, tok)


def discover_lan_node_models(
    base_url: str,
    *,
    auth_token: str | None = None,
    timeout_s: float = LAN_DEFAULT_PROBE_TIMEOUT_S,
    allowed_hosts: Sequence[str] = (),
    node_id: str = "",
    now_fn: Callable[[], float] | None = None,
    cache: bool = True,
) -> list[str]:
    """Best-effort ``GET /v1/models`` served-model ids for a ``lan_compute`` node.

    wp-pi2.2 dynamic model discovery. Never raises and never blocks a launch:
    any failure (SSRF refusal, redirect, timeout, non-JSON body) returns ``[]``
    and the caller falls back to the node's configured ``model_id`` / the route
    default. Successful responses are cached per node for
    :data:`LAN_MODELS_CACHE_TTL_S`; the bearer token is NEVER cached or logged.
    """
    cache_key = str(node_id or "").strip().lower() or str(base_url or "").strip().lower()
    clock = now_fn or time.monotonic
    if cache and cache_key:
        with _LAN_MODELS_CACHE_LOCK:
            hit = _LAN_MODELS_CACHE.get(cache_key)
        if hit:
            try:
                if float(clock()) - float(hit[0]) < LAN_MODELS_CACHE_TTL_S:
                    return list(hit[1])
            except (TypeError, ValueError):
                pass
    try:
        root = _validate_base_url(base_url, allow_private_lan=True, allowed_hosts=allowed_hosts)
    except ValueError:
        return []
    try:
        eff_timeout = max(0.1, min(float(timeout_s), LAN_DEFAULT_PROBE_TIMEOUT_S))
    except (TypeError, ValueError):
        eff_timeout = LAN_DEFAULT_PROBE_TIMEOUT_S
    headers = {"Accept": "application/json"}
    tok = str(auth_token or "").strip()
    if tok:
        headers["Authorization"] = f"Bearer {tok}"
    payload: Any = None
    try:
        opener = urllib.request.build_opener(_RedirectRefusedHandler)
        req = urllib.request.Request(f"{root}/v1/models", method="GET", headers=headers)
        with opener.open(req, timeout=eff_timeout) as resp:
            status = getattr(resp, "status", 200)
            if 200 <= status < 300:
                payload = json.loads(resp.read(1 << 20).decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001 - discovery is best-effort, never fatal
        payload = None
    ids: list[str] = []
    if isinstance(payload, Mapping):
        data = payload.get("data")
        if isinstance(data, list):
            for item in data:
                if isinstance(item, Mapping):
                    # wp-pi2.2 security review: a discovered id is untrusted
                    # server output. Only the strict safe-model charset is
                    # accepted (raw, unstripped, fullmatch), so whitespace,
                    # newlines, control characters and a leading dash can
                    # never reach the meta route, the worker env or a log.
                    mid = str(item.get("id") or "")
                    if mid and _LAN_SAFE_MODEL_RE.fullmatch(mid):
                        ids.append(mid)
    if cache and cache_key and isinstance(payload, Mapping):
        # Cache parsed responses (even an empty list); never cache failures.
        with _LAN_MODELS_CACHE_LOCK:
            _LAN_MODELS_CACHE[cache_key] = (float(clock()), list(ids))
    return ids


def reset_lan_models_cache() -> None:
    """Drop the ``/v1/models`` discovery cache (hermetic tests)."""
    with _LAN_MODELS_CACHE_LOCK:
        _LAN_MODELS_CACHE.clear()


def _parse_node_slots(entry: Mapping[str, Any]) -> int:
    """Operator-configured ``max_slots`` clamped to 1..16 (wp-pi2.2, no hard 2-cap)."""
    raw = entry.get("max_slots", LAN_DEFAULT_MAX_SLOTS)
    try:
        slots = int(raw) if not isinstance(raw, bool) else LAN_DEFAULT_MAX_SLOTS
    except (TypeError, ValueError):
        slots = LAN_DEFAULT_MAX_SLOTS
    if slots <= 0:
        slots = LAN_DEFAULT_MAX_SLOTS
    return max(LAN_MIN_SLOTS, min(slots, LAN_MAX_SLOTS_CAP))


def _resolve_lan_registry_path(registry_path: Any = None) -> str:
    if registry_path is not None and str(registry_path).strip():
        return str(registry_path).strip()
    env_path = os.environ.get("WOLFEPACK_REMOTE_NODES_PATH", "").strip()
    if env_path:
        return env_path
    return os.path.join(os.path.expanduser("~"), ".wolfepack", "remote-nodes.json")


def _load_lan_compute_entries(registry_path: Any = None) -> list[dict[str, Any]]:
    path = _resolve_lan_registry_path(registry_path)
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError, TypeError):
        return []
    entries = raw.get("nodes", []) if isinstance(raw, Mapping) else []
    if not isinstance(entries, list):
        return []
    return [dict(item) for item in entries if isinstance(item, Mapping)]


def select_lan_compute_spillover_target(
    *,
    role: str = "",
    label: str = "",
    priority: str = "",
    workload_class: str = "",
    active_lan_slots: int | Mapping[str, int] = 0,
    registry_path: Any = None,
    probe_fn: Callable[..., tuple[bool, str]] | None = None,
    probe_timeout_s: float = LAN_DEFAULT_PROBE_TIMEOUT_S,
    environ: Mapping[str, str] | None = None,
    now_fn: Callable[[], float] | None = None,
    require_health_probe: bool = True,
    failure_threshold: int = LAN_CIRCUIT_FAILURE_THRESHOLD,
    cooldown_s: float = LAN_CIRCUIT_COOLDOWN_S,
    allowed_hosts: Sequence[str] = (),
    pin_node_id: str = "",
    prefer_node_id: str = "",
    explicit_model: str = "",
    models_fn: Callable[..., Sequence[str]] | None = None,
) -> dict[str, Any]:
    """Select an eligible ``$0 lan_compute`` target (never ``rented_gpu``).

    Enforces:
    - P0 / security / auth / oauth / billing / payment / stripe / secret /
      credential / cve / rbac / migration / tier-3 exclusion.
    - Private LAN / Tailscale / loopback SSRF guard (rejects public IPs,
      cloud metadata, userinfo, non-http(s), obfuscated IPv4).
    - Per-node operator ``max_slots`` clamped to 1..16 (wp-pi2.2; the old hard
      ``<= 2`` cap is gone), ``rented_gpu`` always spend-locked, and a
      ``spend_locked`` node is never a candidate on the pin OR the pool path.
    - wp-pi2.2 node-agnostic routing: ``pin_node_id`` (strict ``node:<id>`` —
      unknown/disabled/spend-locked/rented nodes refuse cleanly), soft
      ``prefer_node_id`` (the deprecated ``lan-m4`` compat preference), and
      least-loaded multi-node ordering ``(prefer desc, priority desc,
      active/max asc, active asc, node_id asc)``.
    - Fast health probe (<= 2s) + cooldown circuit-breaker so a sleeping Mac
      never stalls Pups.
    - Trusted post-scrub Bearer token loaded strictly from ``os.environ``
      (never persisted, never logged, always redacted in errors).
    - Dynamic model resolution (``models_fn`` -> ``GET /v1/models``); ``None``
      disables discovery so hermetic tests never make a network call.
    """
    blocked, block_detail = is_lan_compute_workload_blocked(
        role=role,
        label=label,
        priority=priority,
        workload_class=workload_class,
    )
    if blocked:
        return {
            "selected": False,
            "target": None,
            "reason": "workload_blocked",
            "detail": block_detail,
            "fallback": "helium",
        }

    entries = _load_lan_compute_entries(registry_path)
    pin = str(pin_node_id or "").strip().lower()
    prefer = str(prefer_node_id or "").strip().lower()
    enabled_lan: list[dict[str, Any]] = []
    if pin:
        # wp-pi2.2 strict pin (``node:<id>``): refuse cleanly, never silently spill.
        pinned: dict[str, Any] | None = None
        for entry in entries:
            if str(entry.get("node_id") or "").strip().lower() == pin:
                pinned = entry
                break
        if pinned is None:
            return {
                "selected": False,
                "target": None,
                "reason": "node_not_found",
                "detail": "node %s is not registered in the remote-nodes registry" % pin,
                "fallback": None,
            }
        ncls = str(pinned.get("node_class") or "").strip().lower()
        if ncls != "lan_compute":
            # Hard rule: rented_gpu (and any other class) is spend-locked.
            return {
                "selected": False,
                "target": None,
                "reason": "node_not_lan_compute",
                "detail": "node %s is class %s; only $0 lan_compute nodes are routable" % (pin, ncls or "unknown"),
                "fallback": None,
            }
        if not bool(pinned.get("enabled", False)):
            return {
                "selected": False,
                "target": None,
                "reason": "node_disabled",
                "detail": "node %s is registered but disabled" % pin,
                "fallback": None,
            }
        if bool(pinned.get("spend_locked", False)):
            return {
                "selected": False,
                "target": None,
                "reason": "node_spend_locked",
                "detail": "node %s is spend-locked; $0 lan_compute only" % pin,
                "fallback": None,
            }
        enabled_lan.append(pinned)
    else:
        for entry in entries:
            ncls = str(entry.get("node_class") or "").strip().lower()
            # Hard rule: NEVER spill onto rented_gpu from this selector.
            if ncls != "lan_compute":
                continue
            if not bool(entry.get("enabled", False)):
                continue
            # wp-pi2.2 security review: a spend_locked node is never a pool
            # candidate either — not only on the explicit-pin path above
            # (lan / lan-m4 pools included).
            if bool(entry.get("spend_locked", False)):
                continue
            enabled_lan.append(entry)
        # Deprecated ``lan-m4`` compat: the historical node is ordered first by
        # ``_least_loaded_key`` (below), so it wins while it is healthy and the
        # loop falls through to the least-loaded pool when it is not registered,
        # enabled, full or unreachable.

    if not enabled_lan:
        return {
            "selected": False,
            "target": None,
            "reason": "no_enabled_lan_node",
            "detail": "No enabled lan_compute node found in remote-nodes.json",
            "fallback": "helium",
        }

    env_src = environ if environ is not None else os.environ
    clock = now_fn or time.monotonic
    prober = probe_fn or probe_lan_node_health
    last_reason = "no_enabled_lan_node"
    last_detail = ""

    def _active_count(entry: Mapping[str, Any]) -> int:
        nid = str(entry.get("node_id") or "").strip().lower()
        if isinstance(active_lan_slots, Mapping):
            return int(active_lan_slots.get(nid, 0) or 0)
        return int(active_lan_slots or 0)

    def _least_loaded_key(entry: Mapping[str, Any]):
        """wp-pi2.2 multi-node ordering.

        Leading key: the soft-preferred node (the deprecated ``lan-m4`` compat
        target) when it is registered and enabled. Then priority desc, load
        ratio asc, active asc, node_id asc. Preference leads so an explicit
        ``lan-m4`` request keeps reaching its historical node instead of being
        reordered by load; a full, down or absent preferred node still falls
        through to the pool because the candidate loop skips it.
        """
        nid = str(entry.get("node_id") or "").strip().lower()
        try:
            prio = int(entry.get("priority", 0) or 0)
        except (TypeError, ValueError):
            prio = 0
        slots = _parse_node_slots(entry)
        active = _active_count(entry)
        ratio = (float(active) / float(slots)) if slots > 0 else 1.0
        prefer_rank = 0 if (not prefer or nid != prefer) else 1
        return (-prefer_rank, -prio, ratio, active, nid)

    for entry in sorted(enabled_lan, key=_least_loaded_key):
        node_id = str(entry.get("node_id") or "").strip().lower()
        if not node_id:
            continue

        # SSRF re-validation (never trust registry JSON blindly).
        raw_url = str(entry.get("base_url") or "").strip()
        try:
            base_url = _validate_base_url(
                raw_url,
                allow_private_lan=True,
                allowed_hosts=allowed_hosts,
            )
        except ValueError as exc:
            last_reason = "no_enabled_lan_node"
            last_detail = redact_token_value(f"node {node_id}: {exc}")
            continue

        effective_cap = _parse_node_slots(entry)
        active_count = _active_count(entry)

        if active_count >= effective_cap:
            last_reason = "lan_slots_full"
            last_detail = f"node {node_id} at {active_count}/{effective_cap} active slots"
            continue

        now_ts = float(clock())
        if is_lan_circuit_open(node_id, now=now_ts):
            last_reason = "lan_circuit_open"
            last_detail = f"circuit open for node {node_id}"
            continue

        # Read Bearer token strictly from env (never stored in JSON, never logged).
        env_ref_raw = entry.get("credential_env_ref") or entry.get("auth_token_env") or ""
        env_ref = str(env_ref_raw).strip()
        if env_ref and not _LAN_ENV_VAR_RE.match(env_ref):
            env_ref = ""
        token = str(env_src.get(env_ref) or "").strip() if env_ref else ""
        token_fp = (
            f"sha256:{hashlib.sha256(token.encode('utf-8')).hexdigest()[:12]}"
            if token
            else None
        )

        if require_health_probe:
            try:
                ok, err_detail = prober(
                    base_url,
                    auth_token=token or None,
                    timeout_s=min(float(probe_timeout_s), LAN_DEFAULT_PROBE_TIMEOUT_S),
                    allowed_hosts=allowed_hosts,
                )
            except Exception as exc:  # noqa: BLE001
                ok, err_detail = False, str(exc)
            if not ok:
                opened = record_lan_node_failure(
                    node_id,
                    now=now_ts,
                    failure_threshold=failure_threshold,
                    cooldown_s=cooldown_s,
                )
                last_reason = "lan_circuit_open" if opened else "lan_unreachable"
                last_detail = redact_token_value(
                    f"node {node_id} unreachable: {err_detail or 'probe failed'}",
                    token,
                )
                continue
            record_lan_node_success(node_id)

        # wp-pi2.2 dynamic model resolution: explicit <model> > configured
        # model_id (never "auto") > first id discovered from /v1/models.
        model_id = str(entry.get("model_id") or "").strip()
        if model_id.lower() == "auto":
            model_id = ""
        served_model = str(explicit_model or "").strip() or model_id
        if not served_model and models_fn is not None:
            try:
                discovered = models_fn(
                    base_url,
                    auth_token=token or None,
                    node_id=node_id,
                    allowed_hosts=allowed_hosts,
                )
            except Exception:  # noqa: BLE001 - discovery failure must never block a launch
                discovered = []
            for mid in (discovered or []):
                mid = str(mid or "").strip()
                # Same strict safe-model charset as discovery (defence in depth
                # for an injected ``models_fn``).
                if mid and _LAN_SAFE_MODEL_RE.fullmatch(mid):
                    served_model = mid
                    break

        return {
            "selected": True,
            "reason": "lan_compute_selected",
            "detail": f"selected {node_id} ({active_count}/{effective_cap} slots)",
            "fallback": None,
            "target": {
                "node_id": node_id,
                "label": str(entry.get("label") or node_id).strip(),
                "node_class": "lan_compute",
                "base_url": base_url,
                "engine": str(entry.get("engine") or "llama-cpp").strip().lower(),
                "max_slots": effective_cap,
                "context_ceiling": int(entry.get("context_ceiling") or 65536),
                "auth_token_env": env_ref or None,
                "bearer_token": token or None,
                "token_fingerprint": token_fp,
                "model_id": model_id or None,
                "served_model": served_model or None,
            },
        }

    return {
        "selected": False,
        "target": None,
        "reason": last_reason,
        "detail": redact_token_value(last_detail),
        "fallback": "helium",
    }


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


class PayloadTooLarge(RemoteBasaltError):
    """The request body exceeds the per-route cap (RFC-001 v1.1 §2.2.3/§7.1).

    8 MiB on ``/v1/chat/completions`` and ``/v1/messages``, 4 MiB on
    ``/v1/messages/count_tokens``, 0 B on the GET probes. Refused before
    transport; the message carries the cap and route, never the body.
    """

    code = "remote_payload_too_large"


class PayloadClampViolation(RemoteBasaltError):
    """The payload violates an admitted route's fail-closed clamp (D1 §7.1).

    A missing/non-integer/out-of-range ``max_tokens``, ``n != 1``, an unknown
    top-level field, a generation key on ``count_tokens``, an out-of-range
    ``thinking.budget_tokens``, a server-executed tool type, a remote ``url``
    media source, a ``file_id`` reference, or a body that is not a JSON object
    on a POST route. The message names fields and structural *locations* only —
    never payload values, which may carry secrets.
    """

    code = "remote_payload_clamp_violation"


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


# --- per-route payload clamps (RFC-001 v1.1 §2.2.3 / §7.1, D1) ----------------

def _is_strict_int(value: Any) -> bool:
    """True only for a real ``int`` — a ``bool`` is never an integer here.

    Strict integer/boolean handling (house invariant, cf. ``basalt_slots``):
    ``True``/``False`` are not ``1``/``0`` for clamp purposes, and a float such
    as ``1024.0`` is not an *explicit* integer. A clamp that read either as a
    count would fail open on a type the route contract forbids, so both refuse
    fail closed.
    """
    return isinstance(value, int) and not isinstance(value, bool)


def _is_server_executed_tool_type(type_value: Any) -> bool:
    """True for the server-executed/built-in tool and block families (D1 §7.1).

    Prefix match on the RFC's families (``web_search*``, ``web_fetch*``,
    ``code_execution*``, ``computer_*``, ``bash_*``, ``text_editor_*``) plus the
    exact ``server_tool_use`` block type. Non-string values never match — the
    tools validator refuses those separately.
    """
    if not isinstance(type_value, str):
        return False
    if type_value in SERVER_EXECUTED_TOOL_TYPES:
        return True
    return any(type_value.startswith(prefix) for prefix in SERVER_EXECUTED_TOOL_PREFIXES)


def _validate_openai_clamps(payload: Mapping[str, Any]) -> None:
    """``POST /v1/chat/completions`` clamps (RFC-001 v1.1 §7.1 matrix).

    ``max_tokens`` when present must be an explicit integer in
    ``1..MAX_TOKENS_CEILING``; ``n`` when present must be the integer ``1``
    (never a boolean). An absent key is left to the engine's default — the
    matrix clamps the values a caller may send, not the engine's defaults.
    """
    if "max_tokens" in payload:
        max_tokens = payload["max_tokens"]
        if not _is_strict_int(max_tokens) or not 1 <= max_tokens <= MAX_TOKENS_CEILING:
            raise PayloadClampViolation(
                "chat-completions clamp: max_tokens must be an explicit integer in "
                f"1..{MAX_TOKENS_CEILING} (fail closed)",
                code="remote_payload_clamp_violation",
            )
    if "n" in payload:
        n = payload["n"]
        if not _is_strict_int(n) or n != 1:
            raise PayloadClampViolation(
                "chat-completions clamp: n must be the integer 1 (fail closed)",
                code="remote_payload_clamp_violation",
            )


def _validate_anthropic_top_level(payload: Mapping[str, Any], *, path: str) -> None:
    """Top-level field allowlist (D1 §7.1) — fail closed on unknown fields."""
    allowed = MESSAGES_TOP_LEVEL_FIELDS if path == "/v1/messages" else COUNT_TOKENS_TOP_LEVEL_FIELDS
    unknown = sorted(str(key) for key in payload if key not in allowed)
    if unknown:
        raise PayloadClampViolation(
            f"{path} clamp: unknown top-level field(s) {', '.join(unknown)} are not "
            f"allowlisted ({', '.join(sorted(allowed))}); fail closed",
            code="remote_payload_clamp_violation",
        )


def _validate_anthropic_messages_shape(payload: Mapping[str, Any], *, path: str) -> None:
    """``messages`` must be an array of message objects (fail closed)."""
    messages = payload.get("messages")
    if not isinstance(messages, (list, tuple)):
        raise PayloadClampViolation(
            f"{path} clamp: messages must be an array of message objects (fail closed)",
            code="remote_payload_clamp_violation",
        )
    for index, message in enumerate(messages):
        if not isinstance(message, Mapping):
            raise PayloadClampViolation(
                f"{path} clamp: messages[{index}] must be an object (fail closed)",
                code="remote_payload_clamp_violation",
            )


def _validated_max_tokens(payload: Mapping[str, Any], *, path: str) -> int | None:
    """Validate ``max_tokens`` where the route requires it (D1 §7.1).

    ``/v1/messages`` requires an explicit integer in ``1..MAX_TOKENS_CEILING``
    (fail closed on missing, non-integer, ``<= 0`` or over the node-policy cap)
    and returns it for the ``thinking.budget_tokens`` comparison. Other routes
    carry no ``max_tokens`` (``count_tokens`` rejects it as a generation key)
    and return ``None``.
    """
    if path != "/v1/messages":
        return None
    if "max_tokens" not in payload:
        raise PayloadClampViolation(
            "/v1/messages clamp: max_tokens is required — an explicit integer in "
            f"1..{MAX_TOKENS_CEILING} (fail closed on missing)",
            code="remote_payload_clamp_violation",
        )
    max_tokens = payload["max_tokens"]
    if not _is_strict_int(max_tokens) or not 1 <= max_tokens <= MAX_TOKENS_CEILING:
        raise PayloadClampViolation(
            "/v1/messages clamp: max_tokens must be an explicit integer in "
            f"1..{MAX_TOKENS_CEILING} (fail closed)",
            code="remote_payload_clamp_violation",
        )
    return max_tokens


def _validate_anthropic_thinking(payload: Mapping[str, Any], *, path: str, max_tokens: int | None) -> None:
    """``thinking`` shape + ``budget_tokens`` clamp (D1 §7.1).

    ``thinking`` must be an object. A ``budget_tokens`` it carries must be an
    explicit integer ``<= MAX_TOKENS_CEILING`` and — on ``/v1/messages``, where
    ``max_tokens`` is validated just before — strictly less than ``max_tokens``.
    """
    if "thinking" not in payload:
        return
    thinking = payload["thinking"]
    if not isinstance(thinking, Mapping):
        raise PayloadClampViolation(
            f"{path} clamp: thinking must be an object (fail closed)",
            code="remote_payload_clamp_violation",
        )
    if "budget_tokens" not in thinking:
        return
    budget = thinking["budget_tokens"]
    if not _is_strict_int(budget):
        raise PayloadClampViolation(
            "thinking clamp: budget_tokens must be an explicit integer (fail closed)",
            code="remote_payload_clamp_violation",
        )
    if budget > MAX_TOKENS_CEILING:
        raise PayloadClampViolation(
            f"thinking clamp: budget_tokens must be <= {MAX_TOKENS_CEILING} (fail closed)",
            code="remote_payload_clamp_violation",
        )
    if max_tokens is not None and budget >= max_tokens:
        raise PayloadClampViolation(
            "thinking clamp: budget_tokens must be strictly less than max_tokens (fail closed)",
            code="remote_payload_clamp_violation",
        )


def _validate_anthropic_tools(payload: Mapping[str, Any], *, path: str) -> None:
    """Client function-calling tools only (D1 §7.1).

    A tool's ``type`` must be omitted or ``"custom"``: zero server-side
    execution exists in Basalt/vLLM, so server-executed/built-in tool types
    (``web_search*``, ``web_fetch*``, ``code_execution*``, ``computer_*``,
    ``bash_*``, ``text_editor_*``, ``server_tool_use``) and any other non-custom
    type are refused fail closed.
    """
    if "tools" not in payload:
        return
    tools = payload["tools"]
    if not isinstance(tools, (list, tuple)):
        raise PayloadClampViolation(
            f"{path} clamp: tools must be an array of tool objects (fail closed)",
            code="remote_payload_clamp_violation",
        )
    for index, tool in enumerate(tools):
        if not isinstance(tool, Mapping):
            raise PayloadClampViolation(
                f"{path} clamp: tools[{index}] must be an object (fail closed)",
                code="remote_payload_clamp_violation",
            )
        if "type" not in tool:
            continue  # omitted type = a custom client function tool
        type_value = tool["type"]
        if isinstance(type_value, str) and type_value == "custom":
            continue
        if _is_server_executed_tool_type(type_value):
            raise PayloadClampViolation(
                f"{path} clamp: tools[{index}] carries a server-executed/built-in tool "
                f"type; only client function-calling tools (type omitted or 'custom') "
                f"are permitted (fail closed)",
                code="remote_payload_clamp_violation",
            )
        raise PayloadClampViolation(
            f"{path} clamp: tools[{index}].type must be omitted or 'custom' (fail closed)",
            code="remote_payload_clamp_violation",
        )


def _collect_anthropic_structural_violations(payload: Any, *, path: str) -> list[str]:
    """Walk the whole payload for the D1 §7.1 structural rejections.

    Fail-closed on: any ``source`` that is **not** an object of an explicitly
    allowed type (:data:`ALLOWED_SOURCE_TYPES`) or that carries a ``url`` key
    — security-review fix (wp-1j5.10): a bare-string URL source and an
    otherwise-allowed base64 source with a ``url`` key are both refused on
    both Anthropic routes; file-ID references (``file_id``); and
    server-executed/built-in tool or block types anywhere in the structure —
    preserving G0-R2 SSRF immunity and zero server-side execution. Reported
    locations are structural paths only; a rejected *value* is never echoed
    (it may carry a secret).
    """
    violations: list[str] = []
    allowed_types = ", ".join(sorted(ALLOWED_SOURCE_TYPES))

    def _walk(node: Any, where: str) -> None:
        if isinstance(node, Mapping):
            if "file_id" in node:
                violations.append(f"{where}.file_id (file-ID reference)")
            if "source" in node:
                source = node["source"]
                if not isinstance(source, Mapping):
                    violations.append(
                        f"{where}.source (source must be an object of an explicitly "
                        f"allowed type; a bare string/URL is refused — fail closed)"
                    )
                else:
                    if "url" in source:
                        violations.append(
                            f"{where}.source.url (a URL key on any source is refused "
                            f"even when the type is allowed — G0-R2 SSRF immunity; "
                            f"fail closed)"
                        )
                    # isinstance guard first: an unhashable type value (list,
                    # mapping) must fail closed as a clamp violation, never a
                    # raw TypeError from the membership test.
                    type_value = source.get("type")
                    if not isinstance(type_value, str) or type_value not in ALLOWED_SOURCE_TYPES:
                        violations.append(
                            f"{where}.source.type (source type is not explicitly "
                            f"allowed: {allowed_types})"
                        )
            if _is_server_executed_tool_type(node.get("type")):
                violations.append(f"{where}.type (server-executed tool/block type)")
            for key, value in node.items():
                _walk(value, f"{where}.{key}")
        elif isinstance(node, (list, tuple)):
            for index, value in enumerate(node):
                _walk(value, f"{where}[{index}]")

    _walk(payload, path)
    return violations


def _validate_anthropic_payload(payload: Mapping[str, Any], *, path: str) -> None:
    """Run every D1 §7.1 clamp for an Anthropic route payload — fail closed.

    Order: generation keys (``count_tokens``) -> top-level allowlist -> message
    shape -> ``max_tokens`` (``/v1/messages``) -> ``thinking.budget_tokens`` ->
    ``tools`` -> the structural walk (non-allowed sources, source ``url`` keys,
    ``file_id``, server-executed types). Called by the builders and re-run on
    the final body bytes in :meth:`RemoteBasaltAdapter._dispatch` (defence in
    depth).
    """
    if path == "/v1/messages/count_tokens":
        generation = sorted(str(key) for key in payload if key in COUNT_TOKENS_GENERATION_KEYS)
        if generation:
            raise PayloadClampViolation(
                "/v1/messages/count_tokens clamp: generation key(s) "
                f"{', '.join(generation)} are strictly rejected on this read-only "
                "route (fail closed)",
                code="remote_payload_clamp_violation",
            )
    _validate_anthropic_top_level(payload, path=path)
    _validate_anthropic_messages_shape(payload, path=path)
    max_tokens = _validated_max_tokens(payload, path=path)
    _validate_anthropic_thinking(payload, path=path, max_tokens=max_tokens)
    _validate_anthropic_tools(payload, path=path)
    violations = _collect_anthropic_structural_violations(payload, path=path)
    if violations:
        shown = "; ".join(violations[:5])
        more = f" (+{len(violations) - 5} more)" if len(violations) > 5 else ""
        raise PayloadClampViolation(
            f"{path} clamp: rejected structural content at {shown}{more} (zero "
            f"server-side execution / G0-R2 SSRF immunity; fail closed)",
            code="remote_payload_clamp_violation",
        )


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

#: The dispatch-gate header allowlist for the Anthropic routes (security-review
#: fix, wp-1j5.10): the names the adapter itself sets on that surface (content
#: type, accept, the pinned ``anthropic-version``, a safe ``anthropic-beta``,
#: the adapter-derived sticky keys) plus the strict caller allowlist
#: :data:`ALLOWED_EXTRA_HEADERS`. Enforced in :meth:`RemoteBasaltAdapter._dispatch`
#: in **both** modes, so a hand-built ``built`` dict cannot widen the outbound
#: header set — the inert-mode gap is closed here and in the builder's filter.
#: (Injected :data:`CREDENTIAL_HEADER` is added by ``_finalize_auth_headers``
#: *after* this gate runs, so it is never checked against this set. The chat
#: routes keep their pre-wp-1j5.10 inert-mode behaviour untouched.)
_ANTHROPIC_GATE_ALLOWED_HEADERS: frozenset[str] = frozenset(
    {
        "content-type",
        "accept",
        ANTHROPIC_VERSION_HEADER.lower(),
        ANTHROPIC_BETA_HEADER.lower(),
        HEADER_SESSION_KEY.lower(),
        HEADER_PREFIX_KEY.lower(),
    }
    | {name.lower() for name in ALLOWED_EXTRA_HEADERS}
)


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


_LAN_PRIVATE_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),  # Tailscale CGNAT (RFC 6598)
)

_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset({
    "169.254.169.254",
    "169.254.170.2",
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "fd00:ec2::254",
})


_LINK_LOCAL_NETWORKS: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
)

_ULA_IPV6_NETWORK: ipaddress.IPv6Network = ipaddress.ip_network("fc00::/7")

_NUMERIC_LABEL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|[0-9]+)$")


def _unwrap_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an IP literal and unwrap IPv4-mapped IPv6 addresses (e.g. ``::ffff:169.254.169.254``)."""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True for link-local, unspecified, multicast, or IPv6 ULA (``fc00::/7``) addresses."""
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast:
        return True
    for net in _LINK_LOCAL_NETWORKS:
        if ip.version == net.version and ip in net:
            return True
    if isinstance(ip, ipaddress.IPv6Address) and ip in _ULA_IPV6_NETWORK:
        return True
    return False


def _looks_like_obfuscated_ip(host: str) -> bool:
    """True for decimal/hex/octal/shorthand numeric IPv4 obfuscations.

    Rejects hosts where every dot-separated label is numeric/hex/octal
    (``^(?:0[xX][0-9a-fA-F]+|[0-9]+)$``) unless it is a strict canonical
    dotted-quad IPv4 with no leading zeros (e.g. rejects ``2852039166``,
    ``0xa9fea9fe``, ``0177.0.0.1``, ``127.1``, ``169.254.43518``).
    """
    low = str(host or "").strip().lower().rstrip(".")
    if not low or ":" in low:
        return False
    labels = low.split(".")
    if not all(_NUMERIC_LABEL_RE.match(lbl) for lbl in labels):
        return False
    for lbl in labels:
        if lbl.startswith("0x"):
            return True
        if len(lbl) > 1 and lbl.startswith("0"):
            return True
    if len(labels) != 4:
        return True
    try:
        ipaddress.IPv4Address(low)
    except ValueError:
        return True
    return False


def _is_loopback_host(host: str) -> bool:
    """True for ``localhost`` and any IP in the loopback range (127.0.0.0/8, ::1)."""
    low = host.lower().rstrip(".")
    if low == "localhost":
        return True
    ip = _unwrap_ip(low)
    return ip is not None and ip.is_loopback


def _is_allowed_private_lan_host(host: str, *, allowed_hosts: Sequence[str] = ()) -> bool:
    """True for loopback, RFC1918, Tailscale CGNAT/``.ts.net``, ``.local``, or allowlisted LAN hosts.

    Always rejects obfuscated numeric IPv4 forms, link-local metadata endpoints
    (``169.254.0.0/16``, ``fe80::/10``), IPv6 ULA (``fc00::/7``),
    unspecified/multicast addresses, and public internet IPs.
    """
    low = str(host or "").strip().lower().rstrip(".")
    if not low or low in _BLOCKED_METADATA_HOSTS or _looks_like_obfuscated_ip(low):
        return False
    ip = _unwrap_ip(low)
    if ip is not None:
        if _is_blocked_ip(ip):
            return False
        if ip.is_loopback:
            return True
        return any(ip.version == net.version and ip in net for net in _LAN_PRIVATE_NETWORKS)
    if low == "localhost":
        return True
    if low.endswith(".ts.net") and len(low) > len(".ts.net"):
        return True
    if low.endswith(".local") and len(low) > len(".local"):
        return True
    allow = {
        str(h).strip().lower().rstrip(".")
        for h in (allowed_hosts or ())
        if isinstance(h, str) and h.strip() and "*" not in h and h.strip().lower().rstrip(".") not in _BLOCKED_METADATA_HOSTS
    }
    return low in allow


def _validate_base_url(
    base_url: Any,
    *,
    allow_private_lan: bool = False,
    allowed_hosts: Sequence[str] = (),
) -> str:
    """Should-fix #3: the adapter may only ever talk to an http(s) endpoint.

    Requires an absolute http(s) URL with a host and no userinfo — credentials
    embedded in a URL leak into logs, proxies and redirect targets. Plain
    ``http`` is allowed for loopback only unless ``allow_private_lan=True``
    (strictly reserved for ``node_class='lan_compute'``); link-local/metadata
    endpoints, IPv6 ULA, and obfuscated numeric IPv4 hosts are always refused.
    Returns the normalized URL (trailing slashes stripped).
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
    if allow_private_lan and (parsed.query or parsed.fragment):
        raise ValueError("base_url must not contain query parameters or fragments")
    low_host = host.strip().lower().rstrip(".")
    if low_host in _BLOCKED_METADATA_HOSTS:
        raise ValueError(f"base_url host {host!r} is a blocked metadata endpoint (SSRF guard)")
    if _looks_like_obfuscated_ip(low_host):
        raise ValueError(
            f"obfuscated or non-canonical numeric IPv4 host rejected: {host!r}"
        )
    ip = _unwrap_ip(low_host)
    if ip is not None and _is_blocked_ip(ip):
        raise ValueError(
            f"base_url host {host!r} is in a blocked link-local/unspecified/multicast/ULA range (SSRF guard)"
        )
    if allow_private_lan:
        if not _is_allowed_private_lan_host(low_host, allowed_hosts=allowed_hosts):
            raise ValueError(
                f"lan_compute base_url host {host!r} is not an allowed loopback, RFC1918, "
                "Tailscale, .local, or explicitly allowlisted LAN host"
            )
    elif parsed.scheme == "http" and not _is_loopback_host(host):
        raise ValueError("base_url must be https for non-loopback hosts (plain http is loopback-only)")
    return text.rstrip("/")


class RemoteBasaltAdapter:
    """A mockable, fail-closed adapter for the rented node — OpenAI chat plus
    bounded Anthropic Messages (RFC-001 v1.1 D1, wp-1j5.3/wp-1j5.10).

    Every public dispatch method runs the guardrail chain in order — route
    allowlist -> node enabled -> opt-in/workload gate -> per-route payload
    clamps -> scrub -> sticky headers -> (Anthropic) header boundary — and only
    then, at the final dispatch gate, injects the trusted credential (wp-1j5.10)
    before handing bytes to the transport. The dispatch gate itself re-asserts
    the route, re-derives the URL, re-checks the body bytes against the
    per-route cap and re-validates the payload clamps (defence in depth), so no
    hand-built dict can slip past them. A refusal raises a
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
        node_class: str = "rented_gpu",
        allow_private_lan: bool = False,
        node_id: str | None = None,
        allowed_hosts: Sequence[str] = (),
    ) -> None:
        if str(scrub_mode).strip().lower() not in SCRUB_MODES:
            raise ValueError(f"scrub_mode must be one of: {', '.join(SCRUB_MODES)}")
        norm_class = str(node_class or "").strip().lower()
        if norm_class not in ("rented_gpu", "lan_compute"):
            raise ValueError(f"node_class must be 'rented_gpu' or 'lan_compute' (got {node_class!r})")
        if allow_private_lan and norm_class != "lan_compute":
            raise ValueError("allow_private_lan=True is only permitted for node_class='lan_compute'")
        self.node_class = norm_class
        self.allow_private_lan = bool(allow_private_lan)
        self.node_id = str(node_id).strip() if node_id else basalt_slots.NODE_ID_RENTED
        self.base_url = _validate_base_url(
            base_url,
            allow_private_lan=self.allow_private_lan,
            allowed_hosts=allowed_hosts,
        )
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

    def _filter_anthropic_extra_headers(self, extra: Mapping[str, str] | None) -> dict[str, str]:
        """The Anthropic header boundary (RFC-001 v1.1 D1 §7.1) — **both** modes.

        Stricter than the OpenAI path by design: the Anthropic routes are new
        surface, so they are strict from day one rather than inheriting the
        inert-mode legacy tolerance. Every caller-supplied header is checked:

        - auth-shaped names (:data:`AUTH_HEADER_DENY`, incl. ``x-api-key``) are
          refused in inert mode too — auth comes only from the trusted resolver;
        - the adapter-owned sticky keys (:data:`HEADER_SESSION_KEY` /
          :data:`HEADER_PREFIX_KEY`) are never caller-overridable (D6) — they
          are derived from the ``session_id``/``prefix`` arguments only;
        - ``anthropic-version`` must equal :data:`ANTHROPIC_PINNED_VERSION`
          (case-insensitive name); a matching value is a no-op because the
          adapter injects the pin itself;
        - ``anthropic-beta`` is default-denied except the safe tokens of
          :data:`ANTHROPIC_SAFE_BETA_TOKENS`;
        - any value carrying CR/LF or control characters is refused;
        - everything else must fit the strict :data:`ALLOWED_EXTRA_HEADERS`
          allowlist — enforced in **both** modes (security-review fix,
          wp-1j5.10: the inert-mode legacy tolerance is removed on the
          Anthropic surface, matching the dispatch gate), and injected under
          its canonical spelling.

        Refusals carry the header *name* only, never its value.
        """
        filtered: dict[str, str] = {}
        sticky_names = {HEADER_SESSION_KEY.lower(), HEADER_PREFIX_KEY.lower()}
        for key, value in (extra or {}).items():
            name = str(key).strip()
            lowered = name.lower()
            if lowered in AUTH_HEADER_DENY:
                raise HeaderNotAllowed(
                    f"header {name!r} is auth-shaped; auth comes only from the "
                    f"trusted resolver (x-api-key stays denied on the Anthropic routes)",
                    code="remote_header_not_allowed",
                )
            if lowered in sticky_names:
                raise HeaderNotAllowed(
                    f"header {name!r} is adapter-derived (D6): it is set from the "
                    f"session/prefix arguments and is never caller-overridable",
                    code="remote_header_not_allowed",
                )
            text = str(value)
            if _has_illegal_header_chars(text):
                raise HeaderNotAllowed(
                    f"header {name!r} carries an illegal value (CR/LF or control "
                    f"characters); refusing egress (fail closed)",
                    code="remote_header_not_allowed",
                )
            if lowered == ANTHROPIC_VERSION_HEADER.lower():
                if text.strip() != ANTHROPIC_PINNED_VERSION:
                    raise HeaderNotAllowed(
                        f"header 'anthropic-version' is pinned to "
                        f"{ANTHROPIC_PINNED_VERSION!r} by the adapter; the adapter "
                        f"injects the pin itself and a caller-supplied value must match",
                        code="remote_header_not_allowed",
                    )
                continue  # matching value: no-op, the adapter injects the pin
            if lowered == ANTHROPIC_BETA_HEADER.lower():
                accepted = self._validate_anthropic_beta_value(text, name=name)
                if accepted is not None:
                    filtered[ANTHROPIC_BETA_HEADER] = accepted
                continue
            # Security-review fix (wp-1j5.10): strict in BOTH modes — the
            # inert-mode legacy tolerance would let a hand-built dict carry a
            # non-allowlisted name past the builder; the gate now refuses it
            # too, so close the gap at the source as well.
            canonical = _EXTRA_HEADER_CANONICAL.get(lowered)
            if canonical is None:
                allowed = ", ".join(sorted(ALLOWED_EXTRA_HEADERS))
                raise HeaderNotAllowed(
                    f"header {name!r} is outside the strict extra-header allowlist "
                    f"({allowed}); the Anthropic routes are strict in both modes",
                    code="remote_header_not_allowed",
                )
            filtered[canonical] = text
        return filtered

    @staticmethod
    def _validate_anthropic_beta_value(text: str, *, name: str) -> str | None:
        """Default-deny ``anthropic-beta``: return the cleaned value or ``None``.

        Only the passive, inference-safe tokens of
        :data:`ANTHROPIC_SAFE_BETA_TOKENS` may ever go on the wire (comma-
        separated list). Anything else — the ``mcp-client-*``, ``files-api-*``,
        ``code-execution-*``, ``computer-use-*`` and ``message-batches-*``
        families, an unknown token, an empty list — is a fail-closed refusal.
        The refusal names the safe tokens and the forbidden families but never
        echoes the caller's token values (they are data, not secrets, but the
        invariant is name-not-value everywhere on this path).
        """
        stripped = text.strip()
        if not stripped:
            raise HeaderNotAllowed(
                f"header {name!r} is default-denied: it carries no beta token; "
                f"only {', '.join(sorted(ANTHROPIC_SAFE_BETA_TOKENS))} are permitted",
                code="remote_header_not_allowed",
            )
        tokens = [part.strip() for part in stripped.split(",")]
        for token in tokens:
            if token not in ANTHROPIC_SAFE_BETA_TOKENS:
                raise HeaderNotAllowed(
                    f"header {name!r} is default-denied: only "
                    f"{', '.join(sorted(ANTHROPIC_SAFE_BETA_TOKENS))} are permitted; "
                    f"the mcp-client, files-api, code-execution, computer-use and "
                    f"message-batches families are never allowed",
                    code="remote_header_not_allowed",
                )
        return stripped

    def _revalidate_payload_clamps(self, method: str, path: str, body: bytes) -> None:
        """Re-run the per-route payload clamps on the **final body bytes**.

        Defence in depth at the dispatch gate: a hand-built ``built`` dict (or
        any future code path that skips the builder) cannot ship a payload the
        builders would have refused. A POST body that is not valid JSON, or is
        valid JSON that is not an object, fails closed; otherwise the route's
        clamps run again on the parsed payload. Refusals name fields and
        structural locations only, never payload values.
        """
        if method != "POST":
            return  # the GET probes carry 0 bytes (the cap check already covered them)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise PayloadClampViolation(
                f"{method} {path} clamp: body must be a JSON object (fail closed)",
                code="remote_payload_clamp_violation",
            ) from None
        if not isinstance(payload, Mapping):
            raise PayloadClampViolation(
                f"{method} {path} clamp: body must be a JSON object (fail closed)",
                code="remote_payload_clamp_violation",
            )
        if (method, path) == ("POST", "/v1/chat/completions"):
            _validate_openai_clamps(payload)
        else:
            _validate_anthropic_payload(payload, path=path)

    def _revalidate_anthropic_headers(self, headers: Any) -> None:
        """Re-check the D1 §7.1 header boundary on the **final** headers.

        Defence in depth at the dispatch gate: the builders already enforce the
        full boundary, but a hand-built ``built`` dict must not be able to ship
        a caller-supplied auth header, an out-of-allowlist name, a CRLF value,
        a different ``anthropic-version`` or a forbidden ``anthropic-beta``
        token to the transport. The Anthropic surface is strict from day one,
        so this holds in **both** modes — security-review fix (wp-1j5.10):
        every outbound name must fit :data:`_ANTHROPIC_GATE_ALLOWED_HEADERS`
        (the adapter-owned names it sets itself plus the strict
        :data:`ALLOWED_EXTRA_HEADERS`), which closes the inert-mode gap where
        a hand-built dict could otherwise widen the header set. Refusals carry
        the header *name* only, never its value. (The sticky keys are
        adapter-derived by the builder's sticky step and are *not* refused here:
        D6 is enforced at the public API surface — the caller can never
        override them via ``extra_headers`` — while the gate cannot tell an
        adapter-derived key from a forged one.)
        """
        for key, value in (headers or {}).items():
            name = str(key).strip()
            lowered = name.lower()
            text = str(value)
            if lowered in AUTH_HEADER_DENY:
                raise HeaderNotAllowed(
                    f"header {name!r} is auth-shaped; auth comes only from the "
                    f"trusted resolver (x-api-key stays denied on the Anthropic routes)",
                    code="remote_header_not_allowed",
                )
            if lowered not in _ANTHROPIC_GATE_ALLOWED_HEADERS:
                allowed = ", ".join(sorted(_ANTHROPIC_GATE_ALLOWED_HEADERS))
                raise HeaderNotAllowed(
                    f"header {name!r} is outside the strict header allowlist for the "
                    f"Anthropic routes ({allowed}); enforced at the dispatch gate in "
                    f"both modes; refusing egress (fail closed)",
                    code="remote_header_not_allowed",
                )
            if _has_illegal_header_chars(text):
                raise HeaderNotAllowed(
                    f"header {name!r} carries an illegal value (CR/LF or control "
                    f"characters); refusing egress (fail closed)",
                    code="remote_header_not_allowed",
                )
            if lowered == ANTHROPIC_VERSION_HEADER.lower():
                if text.strip() != ANTHROPIC_PINNED_VERSION:
                    raise HeaderNotAllowed(
                        f"header 'anthropic-version' is pinned to "
                        f"{ANTHROPIC_PINNED_VERSION!r} by the adapter; refusing egress (fail closed)",
                        code="remote_header_not_allowed",
                    )
            elif lowered == ANTHROPIC_BETA_HEADER.lower():
                self._validate_anthropic_beta_value(text, name=name)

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
        # RFC-001 v1.1 §7.1: the OpenAI-route clamps (explicit integer
        # max_tokens in 1..16,384 and n == 1 when present) — strict int, never bool.
        _validate_openai_clamps(payload)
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
        self._assert_body_cap(body, method=method, path=path)
        return {
            "method": method,
            "path": path,
            "url": self._url_for(path),
            "headers": scrubbed_headers,
            "body": body,
            "scan": scan,
        }

    def _assert_body_cap(self, body: bytes, *, method: str, path: str) -> None:
        """Refuse a body over the route's cap (RFC-001 v1.1 §7.1) — fail closed.

        The per-route cap lives in :data:`ROUTE_MAX_BODY_BYTES`; a route missing
        from the map is refused too (fail closed), never sent uncapped.
        """
        cap = ROUTE_MAX_BODY_BYTES.get((method, path))
        if cap is None:
            raise PayloadTooLarge(
                f"route {method} {path} has no declared body cap; refusing egress (fail closed)",
                code="remote_payload_too_large",
            )
        if len(body) > cap:
            raise PayloadTooLarge(
                f"request body of {len(body)} bytes exceeds the {cap}-byte cap for "
                f"{method} {path} (fail closed)",
                code="remote_payload_too_large",
            )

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

    def messages(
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
        """Dispatch ``POST /v1/messages`` (RFC-001 v1.1 D1) through the full chain.

        Same guardrail chain as :meth:`chat_completions`, plus the D1 §7.1 clamps
        for this route: explicit integer ``max_tokens`` in ``1..16,384``, the
        ``thinking.budget_tokens`` clamp, the top-level field allowlist, the
        server-executed-tool and G0-R2 SSRF rejections, the recursive G0-R3
        scrub and the 8 MiB body cap. The header boundary is the strict Anthropic
        one in **both** modes (:meth:`_filter_anthropic_extra_headers`).

        ``lease``: an optional caller-owned slot lease, borrowed and released
        exactly once (wp-1j5.10). ``policy``'s ``project_id`` scopes the trusted
        credential injected at final dispatch (wp-1j5.10).
        """
        pol = policy if isinstance(policy, RemoteInferencePolicy) else RemoteInferencePolicy.from_mapping(policy)
        built = self.build_messages_request(
            messages=messages,
            model=model,
            policy=pol,
            session_id=session_id,
            prefix=prefix,
            extra_headers=extra_headers,
            params=params,
        )
        return self._dispatch(built, request_id=request_id, lease=lease, project_id=pol.project_id)

    def count_tokens(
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
        """Dispatch ``POST /v1/messages/count_tokens`` (RFC-001 v1.1 D1).

        The read-only token-count route: same chain as :meth:`messages` minus
        generation — every generation key (``max_tokens``, ``stream``,
        ``temperature``, ``top_p``, ``top_k``, ``stop_sequences``) is strictly
        refused, the top-level allowlist is the narrower count_tokens set, and
        the body cap is 4 MiB.
        """
        pol = policy if isinstance(policy, RemoteInferencePolicy) else RemoteInferencePolicy.from_mapping(policy)
        built = self.build_count_tokens_request(
            messages=messages,
            model=model,
            policy=pol,
            session_id=session_id,
            prefix=prefix,
            extra_headers=extra_headers,
            params=params,
        )
        return self._dispatch(built, request_id=request_id, lease=lease, project_id=pol.project_id)

    def _build_anthropic_request(
        self,
        path: str,
        *,
        messages: Sequence[Mapping[str, Any]],
        model: str = "qwen4-35b-a3b",
        policy: RemoteInferencePolicy | Mapping[str, Any] | None = None,
        session_id: Any = None,
        prefix: Any = None,
        extra_headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate + clamp + scrub an Anthropic-route request (D1 §7.1).

        Pure and side-effect-free, mirroring :meth:`build_request`: route guard,
        policy gate, message-shape pre-check, payload assembly, the full clamp
        validation, the strict header boundary (both modes), the recursive
        G0-R3 scrub and the per-route body cap. Raises a
        :class:`RemoteBasaltError` subclass on any guardrail failure.
        """
        method, path = self._guard_route("POST", path)
        self._guard_policy(policy)
        if not isinstance(messages, (list, tuple)):
            # Strict from day one on this new surface: a non-container ``messages``
            # (string, mapping, int, None-as-garbage) is a clamp refusal, never a
            # raw TypeError from the iteration below.
            raise PayloadClampViolation(
                f"{path} clamp: messages must be an array of message objects (fail closed)",
                code="remote_payload_clamp_violation",
            )
        message_list: list[dict[str, Any]] = []
        for index, message in enumerate(messages):
            if not isinstance(message, Mapping):
                raise PayloadClampViolation(
                    f"{path} clamp: messages[{index}] must be an object (fail closed)",
                    code="remote_payload_clamp_violation",
                )
            message_list.append(dict(message))
        payload: dict[str, Any] = {
            "model": str(model or "").strip() or "qwen4-35b-a3b",
            "messages": message_list,
        }
        for key, value in (params or {}).items():
            payload.setdefault(str(key), value)
        _validate_anthropic_payload(payload, path=path)
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            # The adapter injects the pinned version itself (D1 §7.1).
            ANTHROPIC_VERSION_HEADER: ANTHROPIC_PINNED_VERSION,
        }
        headers.update(sticky_headers(session_id=session_id, prefix=prefix))
        # D1 §7.1: the strict Anthropic header boundary applies in BOTH modes —
        # this surface is new, so it never inherits the inert-mode tolerance.
        headers.update(self._filter_anthropic_extra_headers(extra_headers))
        # M2/G0-R3: send the SCRUBBED copies — the recursive scrub covers system,
        # messages[*].content, tools[*] and metadata alike.
        scrubbed_headers, scrubbed_payload, scan = self._guard_secrets(headers, payload)
        body = json.dumps(scrubbed_payload).encode("utf-8")
        self._assert_body_cap(body, method=method, path=path)
        return {
            "method": method,
            "path": path,
            "url": self._url_for(path),
            "headers": scrubbed_headers,
            "body": body,
            "scan": scan,
        }

    def build_messages_request(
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
        """Pure builder for ``POST /v1/messages`` — see :meth:`_build_anthropic_request`."""
        return self._build_anthropic_request(
            "/v1/messages",
            messages=messages,
            model=model,
            policy=policy,
            session_id=session_id,
            prefix=prefix,
            extra_headers=extra_headers,
            params=params,
        )

    def build_count_tokens_request(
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
        """Pure builder for ``POST /v1/messages/count_tokens`` (4 MiB cap)."""
        return self._build_anthropic_request(
            "/v1/messages/count_tokens",
            messages=messages,
            model=model,
            policy=policy,
            session_id=session_id,
            prefix=prefix,
            extra_headers=extra_headers,
            params=params,
        )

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
        # RFC-001 v1.1 §7.1 defence in depth: the body bytes themselves are
        # re-checked here — type, per-route cap, and the payload clamps — so a
        # hand-built ``built`` dict cannot ship an uncapped or clamp-violating
        # payload. All of it runs before the in-flight record exists, so a
        # refusal never borrows, strands or releases the caller's lease.
        body = built["body"]
        if not isinstance(body, (bytes, bytearray)):
            raise RemoteBasaltError(
                f"{method} {path} body must be bytes; got {type(body).__name__} (fail closed)",
                code="remote_invalid_body",
            )
        cap = ROUTE_MAX_BODY_BYTES.get((method, path))
        if cap is None:
            raise PayloadTooLarge(
                f"route {method} {path} has no declared body cap; refusing egress (fail closed)",
                code="remote_payload_too_large",
            )
        if len(body) > cap:
            raise PayloadTooLarge(
                f"request body of {len(body)} bytes exceeds the {cap}-byte cap for "
                f"{method} {path} (fail closed)",
                code="remote_payload_too_large",
            )
        body = bytes(body)  # normalize bytearray -> bytes for the transport protocol
        self._revalidate_payload_clamps(method, path, body)
        if path in ("/v1/messages", "/v1/messages/count_tokens"):
            self._revalidate_anthropic_headers(built.get("headers"))
        # wp-1j5.10 trusted auth: the final gate — post-scrub, post-policy,
        # post-route-recheck credential injection from the trusted resolver
        # only. It runs *before* the in-flight record is registered, so a
        # credential failure never borrows, strands or releases the caller's
        # lease; the merged cancel-lease semantics are untouched.
        headers, fingerprint = self._finalize_auth_headers(built, project_id=project_id)
        rid = str(request_id or self._next_request_id())
        record = InFlightRequest(
            request_id=rid,
            node_id=self.node_id,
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
                    body=body,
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
