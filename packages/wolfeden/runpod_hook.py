#!/usr/bin/env python3
"""Default-off RunPod provider hook for the $20 RTX 5090 pilot (wp-1j5.10).

The wp-1j5.10 readiness audit (bead note 20261224) recorded that the rented-node
adapter is merged but **inert**: "no provider catalog/CCR/howl production importer
or real provider hook ... Provider hook can be developed default-off against
injected mock and no credentials; execution remains strictly gated." This module
is that hook: the one bounded, inert provider-wiring seam a future live dispatch
would attach to — and, in this milestone, **mock-transport only**.

What it is
----------
A thin provider-wiring layer in front of :mod:`remote_basalt_adapter` (the
wp-1j5.7 fail-closed adapter) that adds exactly three things and nothing else:

1. **A default-off, explicit-wiring gate stack.** Every
   :meth:`RunPodHook.dispatch_chat` call runs, in order and before any transport
   call: injected inert transport present -> transport not live -> opt-in /
   workload policy gate -> fleet ``rented_node_policy`` gate -> trusted project
   identity present -> trusted credential resolver wired. Any missing piece
   refuses fail closed with a typed error and **zero egress**; the hook never
   falls through to a paid or local provider (a refusal is a refusal — the
   caller's own spillover chain, if any, lives outside this module).
2. **Structural inertness.** The hook never constructs a transport (no
   ``UrllibTransport`` default can ever reach the adapter), never reads
   ``os.environ`` for a URL or credential, refuses a non-loopback ``base_url``
   at construction, and refuses at dispatch any transport that does not declare
   **exactly** ``is_live = False`` (missing/``None``/any other value fails closed
   as live). The
   host environment can neither enable the hook nor aim it: an absent
   ``rented_node_policy`` is filled with the conservative default (``off``) in
   the hook's **own copy** of the fleet mapping, so ``WOLFEPACK_RENTED_NODE_POLICY``
   is never consulted and the caller's mappings are never mutated (no opt-in
   mutation, no spend, no config writes — the hook reads what it is handed).
3. **Truthful attempt accounting with a conservative lease boundary.** Each
   dispatch is recorded as a :class:`HookAttempt` in an in-process ledger. The
   caller-owned slot ``lease`` is wrapped in a :class:`_RecordingLease` so the
   hook can prove the release happened **exactly once** — by the adapter
   (cancel/completion/error path) or, when the adapter refused before borrowing,
   by the hook itself (a pre-dispatch refusal must never strand the caller's
   lease). Accounting is conservative by design:

   - a cancelled dispatch is recorded ``cancelled_unconfirmed`` and **never**
     claims provider-side cancellation — a mock cancel is local cooperation, not
     proof the remote stopped (:data:`PROVIDER_CANCEL_CONFIRMED` stays
     ``False`` for the whole milestone);
   - capacity is declared reusable (``capacity_reusable``) only when the
     outcome is known-safe: a completed dispatch with a confirmed (or absent)
     lease release, or a pre-dispatch refusal (nothing egressed). A cancelled,
     errored, cancel-requested-after-registration, or failed/unknown-release
     attempt keeps ``capacity_reusable=False`` so no surface can free or reuse
     rented capacity while remote inference may still be running. In this
     milestone ``capacity_reusable`` is **reporting only** — the hook is
     unwired, so no live surface consumes the verdict yet. When a live
     lifecycle (Phase 3) attaches it, ``False`` must be honoured as a hard
     do-not-free signal while remote inference may still be running, and
     ``True`` is an advisory known-safe outcome, never licence to skip
     provider-side verification;
   - a lease release that returns ``False`` or raises is recorded ``failed``
     (truthfully, never swallowed silently) and also blocks capacity reuse.

What it is not
--------------
- **Not wired into anything.** No server route, dispatch path, fleet planner or
  lifecycle surface calls this module; it is inert until a future milestone
  explicitly attaches it under the live gates below. Local dispatch is
  untouched.
- **Not a D1 change.** The Anthropic surface (``/v1/messages``) stays out: the
  hook dispatches only through the adapter's existing G0-R1 allowlist, pending
  RFC-owner (Vesper) sign-off and the canonical RFC commit.
- **Not a provider catalog.** RunPod-specific auth schemes, the GraphQL control
  plane, provisioning and billing remain out of scope (spec §7.2 / wp-1j5.9).
- **Not a spend surface.** No budget ledger, no accrual, no provisioning call,
  no credential storage read. The credential reaches the wire only through the
  injected trusted resolver (wp-1j5.10), and only its fingerprint is ever
  recorded (by the adapter, not here).

Remaining live gates (also reported by :meth:`RunPodHook.status`)
------------------------------------------------------------------
D1 RFC sign-off; G0-A live rates/billing semantics; G0-B engine parity and the
SSE/cancel canary; G0-C provider data policy and the CEO per-project egress
opt-in decision; G0-D console/key scope; provider-side cancel/completion
acknowledgment (mock latency is not proof of remote stop); Phase 3 lifecycle
coordination; Phase 4 CEO spend approval (wp-1j5.9). Until those land, this
hook stays default-off and mock-transport-only.

Stdlib-only. Hermetic by construction: the only transports it accepts are
injected non-live fakes, the only credential source is an injected resolver, and
no code path opens a socket or reads a secret.
"""
from __future__ import annotations

import dataclasses
import threading
import time
import urllib.parse
from typing import Any, Callable, Mapping, Sequence

import fleet_planner
import remote_basalt_adapter

__all__ = [
    "PROVIDER",
    "HOOK_NAME",
    "DEFAULT_BASE_URL",
    "PROVIDER_CANCEL_CONFIRMED",
    "LIVE_GATES_PENDING",
    "STATE_COMPLETED",
    "STATE_CANCELLED",
    "STATE_ERROR",
    "STATE_REFUSED",
    "RELEASE_NO_LEASE",
    "RELEASE_NOT_BORROWED",
    "RELEASE_CONFIRMED",
    "RELEASE_FAILED",
    "RELEASE_UNKNOWN",
    "RELEASE_OWNER_ADAPTER",
    "RELEASE_OWNER_HOOK",
    "RunPodHookError",
    "HookTransportRequired",
    "LiveTransportRefused",
    "HookRequestIdInUse",
    "RunPodHook",
    "HookAttempt",
]

#: The pilot's provider (matches ``rented_node_lifecycle.DEFAULT_PROVIDER``).
#: The hook is RunPod-shaped but speaks only the OpenAI-compatible surface the
#: adapter's G0-R1 allowlist permits; provider-catalog concerns stay out.
PROVIDER = "runpod"

HOOK_NAME = "runpod_hook"

#: The inert local endpoint the hook may point at. The adapter's own default —
#: a loopback Basalt-shaped URL, never a real provider endpoint. The hook
#: refuses anything else at construction (no real URLs).
DEFAULT_BASE_URL = "http://127.0.0.1:8085"

#: wp-1j5.10 conservative boundary: **no** dispatch in this milestone may claim
#: provider-side cancellation. A mock/local cancel is cooperative only; the
#: field exists on every attempt so a future live gate can flip it *with proof*
#: (a verified provider cancel acknowledgment), never before.
PROVIDER_CANCEL_CONFIRMED = False

#: The gates that must land before any live dispatch wiring (bead wp-1j5.10
#: notes; spec §2.5). Reported verbatim by :meth:`RunPodHook.status`.
LIVE_GATES_PENDING: tuple[str, ...] = (
    "D1: /v1/messages allowlist amendment pending RFC-owner (Vesper) sign-off and a canonical RFC commit",
    "G0-A: live provider rates, storage/egress pricing and billing-granularity semantics unverified",
    "G0-B: pod engine parity (Basalt-Linux vs vLLM ladder) and the SSE/cancel canary unmeasured",
    "G0-C: provider data policy and the per-project egress opt-in decision (CEO) pending",
    "G0-D: provider console/key scope unclear (wp-9jw)",
    "provider-side cancel/completion acknowledgment unverified — mock cancel latency is not proof of remote stop; conservative capacity accounting holds until verified",
    "Phase 3 lifecycle coordination (ledger/breaker/telemetry wiring) not started",
    "Phase 4 CEO spend approval (wp-1j5.9) — no paid dispatch or provisioning until then",
    "live transport wiring: the hook refuses live transports by design; a future live seam needs its own security review and RFC-001 reconciliation",
)

# --- attempt states (the ledger's terminal vocabulary) ------------------------

#: The adapter returned a response: egress completed.
STATE_COMPLETED = "completed"
#: The adapter raised :class:`remote_basalt_adapter.RequestCancelled`: the send
#: was entered and the dispatch unwound cooperatively, but **nothing proves the
#: remote stopped** — hence ``cancelled_unconfirmed``, never ``cancelled``.
STATE_CANCELLED = "cancelled_unconfirmed"
#: A non-adapter-guard exception escaped the dispatch (e.g. the transport
#: exploded, or a payload that cannot be JSON-encoded): the egress outcome is
#: unknown, so accounting is conservative. (A pre-egress ``TypeError`` is
#: deliberately over-accounted as unknown — the safe direction.)
STATE_ERROR = "error"
#: An adapter guard refusal (:class:`remote_basalt_adapter.RemoteBasaltError`,
#: which by construction is raised before the transport send — the only
#: post-send refusal is ``RequestCancelled``, classified above) or a hook gate
#: refusal: nothing egressed.
STATE_REFUSED = "refused_pre_dispatch"

# --- lease release outcomes (conservative accounting vocabulary) --------------

#: The caller passed no lease: the hook borrowed nothing.
RELEASE_NO_LEASE = "no_lease"
#: The caller passed a lease but the dispatch refused before the adapter
#: borrowed it: the caller still holds their lease (the hook never touched it).
RELEASE_NOT_BORROWED = "not_borrowed"
#: ``lease.release()`` returned ``True`` — the release is confirmed.
RELEASE_CONFIRMED = "confirmed"
#: ``lease.release()`` returned ``False`` or raised — the slot lock may still
#: be held; recorded truthfully, never swallowed silently.
RELEASE_FAILED = "failed"
#: ``lease.release()`` returned anything else (e.g. ``None``): no signal, so
#: accounting stays conservative. Only a *confirmed* release frees capacity.
RELEASE_UNKNOWN = "unknown"

#: Who performed the wrapper's single release: the adapter's
#: cancel/completion/error path, or the hook's own pre-dispatch fallback (a
#: refusal that never reached the borrow).
RELEASE_OWNER_ADAPTER = "adapter"
RELEASE_OWNER_HOOK = "hook_pre_dispatch"


# --- errors ------------------------------------------------------------------


class RunPodHookError(remote_basalt_adapter.RemoteBasaltError):
    """Base for the hook's own wiring refusals (subclasses the adapter's base
    so callers can catch either taxonomy)."""

    code = "runpod_hook_error"


class HookTransportRequired(RunPodHookError):
    """No transport was injected. The hook never constructs one itself — in
    particular it never defaults to the production ``UrllibTransport`` — so a
    missing transport is a fail-closed refusal, not a fallback (wp-1j5.10)."""

    code = "runpod_hook_transport_required"


class LiveTransportRefused(RunPodHookError):
    """The injected transport does not declare **exactly** ``is_live = False``:
    it is live, or cannot be proven non-live (missing ``is_live``, ``None``,
    ``0`` or any other value — fail closed). A mock-transport-only milestone
    refuses to register a production transport (no sockets, no real egress).
    A future live seam is a separate, security-reviewed decision."""

    code = "runpod_hook_live_transport_refused"


class HookRequestIdInUse(RunPodHookError):
    """The request id is already outstanding on this hook. Dispatching twice
    with one id would misdirect cancels and orphan ledger entries, so the
    second dispatch refuses fail closed before anything is registered."""

    code = "runpod_hook_request_id_in_use"


# --- the recording lease wrapper ----------------------------------------------


class _RecordingLease:
    """A thread-safe, exactly-once release recorder around a caller lease.

    The adapter releases a borrowed lease through ``lease.release()`` and
    swallows any exception it raises; this wrapper sits between the two so the
    hook can (a) prove the caller's lease was released **at most once** across
    every racing path — the adapter's cancel/completion/error release, a
    concurrent :meth:`RunPodHook.cancel`, and the hook's own pre-dispatch
    fallback — and (b) record the release *outcome* truthfully: ``True`` is
    confirmed, ``False`` or a raise is failed, anything else unknown. Only a
    confirmed release (or no lease at all) frees capacity in the attempt
    accounting; a failed or unknown one keeps ``capacity_reusable=False``.

    ``release()`` delegates to the inner lease **outside** this wrapper's lock
    (caller code must never run under a hook lock); the exactly-once flag is
    claimed under the lock first, so a double call is a recorded no-op.
    """

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self._lock = threading.Lock()
        #: True once the single delegated release has been claimed.
        self.released = False
        #: Observability: how many times ``release()`` was entered (may exceed
        #: the one real release when racing callers find the claim taken).
        self.release_entered = 0
        #: :data:`RELEASE_CONFIRMED` / ``RELEASE_FAILED`` / ``RELEASE_UNKNOWN``
        #: after the delegated release; ``None`` before it.
        self.outcome: str | None = None

    def release(self) -> Any:
        with self._lock:
            self.release_entered += 1
            if self.released:
                # A racing path already claimed the single release (the
                # adapter's exactly-once claim, or the hook's fallback).
                return True
            self.released = True
        try:
            result = self.inner.release()
        except Exception:  # noqa: BLE001 - record the failure truthfully, then let the caller's path decide
            with self._lock:
                self.outcome = RELEASE_FAILED
            raise
        with self._lock:
            if result is True:
                self.outcome = RELEASE_CONFIRMED
            elif result is False:
                self.outcome = RELEASE_FAILED
            else:
                self.outcome = RELEASE_UNKNOWN
        return result


# --- the attempt ledger record -------------------------------------------------


@dataclasses.dataclass
class HookAttempt:
    """One :meth:`RunPodHook.dispatch_chat` call, recorded from reservation
    (the atomic rid claim under the hook lock).

    ``state`` is ``None`` while the dispatch is alive (reserved, passing the
    gate stack, or outstanding) and one of the ``STATE_*`` constants once
    terminal. ``cancel_requested`` records a :meth:`RunPodHook.cancel` that
    landed while the attempt was alive — including the **gate window**
    (reserved, not yet promoted) and the **registration-before-send window**
    (outstanding; the adapter had no record to cancel yet). In both the
    dispatch may still egress; a completed attempt that egressed after a
    cancel request keeps ``capacity_reusable=False`` because the hook cannot
    claim the cancel stopped anything.
    """

    request_id: str
    project_id: str
    #: ``None`` until terminal (see the ``STATE_*`` constants).
    state: str | None = None
    registered_at: float = dataclasses.field(default_factory=time.monotonic)
    ended_at: float | None = None
    #: The caller passed a ``lease=`` to this dispatch.
    lease_passed: bool = False
    #: The inner lease object the caller passed (identity-compared by the
    #: hook's borrow guard; the per-dispatch wrappers defeat the adapter's own
    #: object-identity double-booking check). Never serialized.
    inner_lease: Any = None
    #: A cancel was requested while this attempt was outstanding.
    cancel_requested: bool = False
    #: Typed refusal/error code (``RemoteBasaltError.code`` or exception class
    #: name); ``None`` for a clean completion.
    error_code: str | None = None
    release_outcome: str = RELEASE_NO_LEASE
    release_owner: str | None = None
    #: Always ``False`` in this milestone (:data:`PROVIDER_CANCEL_CONFIRMED`):
    #: a mock cancel is never provider-side proof.
    provider_cancel_confirmed: bool = PROVIDER_CANCEL_CONFIRMED
    #: Conservative boundary: ``True`` only when the outcome is known-safe
    #: (completed with a confirmed/absent release and no cancel request, or a
    #: pre-dispatch refusal). Cancelled, errored, cancel-requested or
    #: failed/unknown-release attempts stay ``False`` so no surface frees or
    #: reuses rented capacity while remote inference may still be running.
    #: **Reporting only in this milestone** — the hook is unwired, so no live
    #: lifecycle consumes this verdict yet; a future Phase 3 consumer must
    #: treat ``False`` as a hard do-not-free signal and ``True`` as advisory,
    #: never as licence to skip provider-side verification.
    capacity_reusable: bool = False

    def as_dict(self) -> dict[str, Any]:
        """A JSON-safe observability view — never carries a credential."""
        return {
            "request_id": self.request_id,
            "project_id": self.project_id,
            "state": self.state,
            "registered_at": self.registered_at,
            "ended_at": self.ended_at,
            "lease_passed": self.lease_passed,
            "cancel_requested": self.cancel_requested,
            "error_code": self.error_code,
            "release_outcome": self.release_outcome,
            "release_owner": self.release_owner,
            "provider_cancel_confirmed": self.provider_cancel_confirmed,
            "capacity_reusable": self.capacity_reusable,
        }


# --- the hook ------------------------------------------------------------------


class RunPodHook:
    """The default-off, mock-transport-only RunPod provider hook (wp-1j5.10).

    Construction wires the hook; it never enables it. A dispatch runs the full
    gate stack only when **every** piece is explicitly injected and passes:

    - ``transport``: an explicitly **declared, injected, non-live** mock
      transport — a hermetic fake in this milestone — whose ``is_live`` is the
      **exact** boolean ``False``. A missing attribute, ``None``, ``0`` or any
      other value fails closed as live (:class:`LiveTransportRefused`); the
      hook never fills in a non-live default. There is **no live transport
      registration** anywhere in this module and none is permitted: ``None``
      refuses (:class:`HookTransportRequired`). The hook never constructs one.
    - ``credential_resolver``: an injected trusted credential resolver (the
      adapter's :class:`remote_basalt_adapter.TrustedCredentialResolver`
      contract, or any callable/object shape it accepts). Missing refuses
      (:class:`remote_basalt_adapter.CredentialRequired`).
    - ``policy`` per dispatch: must pass the opt-in/workload gate **and** carry
      a non-empty ``project_id`` — the trusted authenticated project identity
      the resolver's credential is scoped to. A ``RemoteInferencePolicy``
      instance passes through unchanged (the adapter's declared contract); a
      mapping is normalised via ``RemoteInferencePolicy.from_mapping``.
    - ``fleet_policy``: the hook's own default is an explicit
      ``{"rented_node_policy": "off"}`` in its **copy** of the mapping, so the
      host environment can never enable the hook and a present-but-garbled
      value reads as ``off`` through the shared conservative parser
      (``fleet_planner.normalize_rented_node_policy``).

    ``base_url`` is validated at construction: http(s), no userinfo, and
    **loopback-only** — the hook physically cannot be aimed at a real endpoint
    in this milestone. A non-loopback URL is a ``ValueError``.

    Every refusal raises a typed error and leaves zero egress; nothing in the
    hook falls through to a paid or local provider. Local dispatch is
    untouched: no existing code path calls this module.
    """

    def __init__(
        self,
        *,
        transport: Any = None,
        credential_resolver: Any = None,
        base_url: str = DEFAULT_BASE_URL,
        fleet_policy: Mapping[str, Any] | None = None,
        scrub_mode: str = remote_basalt_adapter.DEFAULT_SCRUB_MODE,
        timeout_s: float = 30.0,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        if str(scrub_mode).strip().lower() not in remote_basalt_adapter.SCRUB_MODES:
            raise ValueError(
                f"scrub_mode must be one of: {', '.join(remote_basalt_adapter.SCRUB_MODES)}"
            )
        # Fail fast on a malformed transport injection (duck-typed like the
        # adapter: ``send``/``cancel`` callables). Liveness is *not* checked
        # here — it is a dispatch-time typed refusal (``LiveTransportRefused``)
        # so an unwired or mis-wired hook stays constructible and inert.
        if transport is not None:
            if not callable(getattr(transport, "send", None)) or not callable(
                getattr(transport, "cancel", None)
            ):
                raise ValueError(
                    "transport must be an injected Transport instance (send/cancel callables); "
                    "the hook never constructs a transport itself"
                )
        # Coerce like the adapter (instance / resolve-bearing object / callable
        # / None); a malformed resolver is a construction-time ValueError.
        self._credential_resolver = remote_basalt_adapter._coerce_resolver(credential_resolver)
        self._base_url = self._validate_loopback_base_url(base_url)
        if fleet_policy is not None and not isinstance(fleet_policy, Mapping):
            raise ValueError("fleet_policy must be a mapping or None")
        # Snapshot the caller's mapping: the hook reads a copy and never
        # mutates the caller's object (no opt-in mutation), nor re-reads it
        # after construction.
        self._fleet_policy: dict[str, Any] | None = dict(fleet_policy) if fleet_policy is not None else None
        self._transport = transport
        self._scrub_mode = str(scrub_mode).strip().lower()
        self._timeout_s = float(timeout_s)
        self._now = now_fn or time.monotonic
        self._lock = threading.RLock()
        self._adapter: remote_basalt_adapter.RemoteBasaltAdapter | None = None
        self._counter = 0
        #: Every attempt ever recorded (bounded by the hook's lifetime; a
        #: per-wiring instance is short-lived by design).
        self._attempts: list[HookAttempt] = []
        #: Outstanding (non-terminal, promoted) attempts keyed by request id.
        self._outstanding: dict[str, HookAttempt] = {}
        #: Attempts whose rid is atomically claimed (reserved) while they pass
        #: the gate stack, keyed by request id. The uniqueness check and the
        #: reservation are ONE critical section; promotion to ``_outstanding``
        #: happens together with the lease-borrow check — also one atomic step.
        self._reserved: dict[str, HookAttempt] = {}

    # -- construction guards ---------------------------------------------------

    @staticmethod
    def _validate_loopback_base_url(base_url: Any) -> str:
        """Normalize via the adapter, then enforce the hook's loopback-only rule.

        The adapter allows ``https`` to any host; the hook (mock-transport-only
        milestone) refuses **any** non-loopback endpoint — no real URLs, now or
        by accident. Widening this is a live-gate decision (G0-B /
        provisioning), not a hook change.
        """
        normalized = remote_basalt_adapter._validate_base_url(base_url)
        host = urllib.parse.urlparse(normalized).hostname or ""
        if not remote_basalt_adapter._is_loopback_host(host):
            raise ValueError(
                "the RunPod hook accepts only loopback base URLs in the mock-transport-only "
                f"milestone (got host {host!r}); a real endpoint is a live-gate decision"
            )
        return normalized

    def _derived_fleet_policy(self) -> dict[str, Any]:
        """The hook's **own copy** of the fleet mapping, default-off filled in.

        An absent ``rented_node_policy`` is filled with the conservative
        default (``off``), so ``adapter_enabled``'s key-presence rule always
        sees a present key and ``WOLFEPACK_RENTED_NODE_POLICY`` is never
        consulted: the host environment can neither enable nor disable the
        hook. A present value (including garbage or ``None``) decides through
        the shared conservative parser. The caller's mapping is never touched.
        """
        derived = dict(self._fleet_policy) if self._fleet_policy is not None else {}
        if "rented_node_policy" not in derived:
            derived["rented_node_policy"] = fleet_planner.DEFAULT_RENTED_NODE_POLICY
        return derived

    def _next_request_id(self) -> str:
        with self._lock:
            self._counter += 1
            return f"rph-{self._counter:06d}"

    def _ensure_adapter(self) -> remote_basalt_adapter.RemoteBasaltAdapter:
        """Lazily build the wrapped adapter — only after every gate passed.

        Defence in depth: the transport and resolver re-checks here guarantee
        the adapter can **never** be constructed with ``transport=None`` (which
        would default to the production ``UrllibTransport``) or a live
        transport, no matter how the gate order changes later.
        """
        with self._lock:
            if self._transport is None:
                raise HookTransportRequired(
                    "the RunPod hook requires an explicitly injected transport (fail closed)",
                    code="runpod_hook_transport_required",
                )
            if not self._transport_is_non_live(self._transport):
                raise LiveTransportRefused(
                    "the RunPod hook is mock-transport-only: the transport must declare "
                    "is_live as exactly False; missing/None/any other value is treated "
                    "as live and refused (fail closed)",
                    code="runpod_hook_live_transport_refused",
                )
            if self._adapter is None:
                self._adapter = remote_basalt_adapter.RemoteBasaltAdapter(
                    base_url=self._base_url,
                    transport=self._transport,
                    scrub_mode=self._scrub_mode,
                    timeout_s=self._timeout_s,
                    fleet_policy=self._derived_fleet_policy(),
                    now_fn=self._now,
                    credential_resolver=self._credential_resolver,
                )
            return self._adapter

    # -- public API -------------------------------------------------------------

    def dispatch_chat(
        self,
        *,
        messages: Sequence[Mapping[str, Any]],
        policy: remote_basalt_adapter.RemoteInferencePolicy | Mapping[str, Any] | None,
        model: str = "qwen4-35b-a3b",
        session_id: Any = None,
        prefix: Any = None,
        extra_headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        lease: Any = None,
    ) -> remote_basalt_adapter.TransportResponse:
        """Dispatch one chat completion through the full gate stack (the hook's
        only egress entrypoint).

        Gate order (every refusal is typed, fail closed, zero egress):
        request-id claim (atomic reservation) -> transport present -> transport
        not live -> opt-in/workload policy -> fleet ``rented_node_policy`` ->
        trusted project identity -> trusted credential resolver -> lease borrow
        (atomic with promotion). Only a dispatch that passes all of them
        borrows the caller's ``lease`` (wrapped) and reaches the adapter —
        which then runs its own guardrail chain again (route re-assertion,
        scrub, trusted post-scrub credential injection) before the injected,
        declared non-live mock transport (there is no live transport
        registration in this module).

        ``policy`` is either a ``RemoteInferencePolicy`` instance (passed
        through unchanged, the adapter's declared contract) or a mapping
        (normalised via ``from_mapping``).

        ``request_id`` is optional; when absent the hook generates one
        (``rph-NNNNNN``) and the attempt ledger is the record of it. Returns the
        adapter's :class:`remote_basalt_adapter.TransportResponse` unchanged;
        every refusal/cancellation/error propagates as the typed exception
        after the attempt ledger recorded it truthfully.
        """
        rid = str(request_id).strip() if request_id is not None else ""
        if not rid:
            rid = self._next_request_id()
        # Atomic rid claim (owner fix F1, wp-1j5.10): the uniqueness check and
        # the attempt's registration are ONE critical section under the hook
        # lock, so a duplicate rid can never slip through between check and
        # register. The attempt is *reserved* while the gate stack runs and is
        # promoted only together with the lease-borrow check — itself one
        # atomic step — so exactly one concurrent dispatch can win a given rid
        # or inner lease, and a refused duplicate never pops or releases
        # another attempt's registration or lease (owner fix F2: every
        # finalization removes entries by identity, never by rid alone).
        attempt = HookAttempt(
            request_id=rid,
            project_id="",  # filled in right after policy normalisation
            registered_at=self._now(),
            lease_passed=lease is not None,
            inner_lease=lease,
        )
        with self._lock:
            if rid in self._outstanding or rid in self._reserved:
                # Refused before this dispatch touches anything: a duplicate id
                # would misdirect cancels and orphan ledger rows.
                raise HookRequestIdInUse(
                    f"request id {rid} is already reserved or outstanding on this hook",
                    code="runpod_hook_request_id_in_use",
                )
            self._attempts.append(attempt)
            self._reserved[rid] = attempt
        try:
            # A RemoteInferencePolicy instance passes through unchanged (owner
            # fix F2 support: the declared contract); a mapping normalises.
            pol = (
                policy
                if isinstance(policy, remote_basalt_adapter.RemoteInferencePolicy)
                else remote_basalt_adapter.RemoteInferencePolicy.from_mapping(policy)
            )
            attempt.project_id = pol.project_id
            # Gate stack: every refusal finalizes the attempt (zero egress) and
            # raises. The hook never falls through to a paid or local provider.
            self._guard_wiring()
            self._guard_policy(pol)
            self._guard_identity_and_resolver(pol)
            # Lease borrow and promotion are atomic: exactly one concurrent
            # dispatch can win a given inner lease.
            with self._lock:
                self._guard_lease_borrow_locked(lease)
                if self._reserved.get(rid) is attempt:
                    del self._reserved[rid]
                self._outstanding[rid] = attempt
        except Exception as exc:
            self._finalize_refused(attempt, exc)
            raise
        wrapper = _RecordingLease(lease) if lease is not None else None
        try:
            adapter = self._ensure_adapter()
            response = adapter.chat_completions(
                messages=messages,
                model=model,
                policy=pol,
                session_id=session_id,
                prefix=prefix,
                extra_headers=extra_headers,
                params=params,
                request_id=rid,
                lease=wrapper,
            )
        except remote_basalt_adapter.RequestCancelled as exc:
            # The send was entered and unwound cooperatively; the remote's state
            # is unproven — never recorded as a confirmed provider cancel.
            self._finalize(attempt, state=STATE_CANCELLED, error_code=exc.code, wrapper=wrapper)
            raise
        except remote_basalt_adapter.RemoteBasaltError as exc:
            # Every adapter guard refusal is raised before the transport send
            # (the only post-send refusal is RequestCancelled, above): nothing
            # egressed, so the attempt is a truthful pre-dispatch refusal.
            self._finalize(
                attempt, state=STATE_REFUSED, error_code=getattr(exc, "code", None), wrapper=wrapper
            )
            raise
        except Exception as exc:
            # A non-guard escape (transport exploded, payload not
            # JSON-encodable, ...): the egress outcome is unknown, so the
            # accounting stays conservative.
            self._finalize(
                attempt,
                state=STATE_ERROR,
                error_code=type(exc).__name__,
                wrapper=wrapper,
            )
            raise
        self._finalize(attempt, state=STATE_COMPLETED, error_code=None, wrapper=wrapper)
        return response

    def cancel(self, request_id: str) -> dict[str, Any]:
        """Cancel an outstanding dispatch, truthfully (G0-R5; wp-1j5.10).

        Delegates to the adapter's :meth:`~remote_basalt_adapter.RemoteBasaltAdapter.cancel_request`
        — cooperative cancellation with the caller's lease released exactly
        once — and augments the result with the hook's accounting facts:

        - ``cancel_requested``: whether this cancel was recorded on the live
          attempt. Two windows matter: the **gate window** (the attempt is
          reserved, still passing the gate stack) and the **registration-before-
          send window** (the attempt is outstanding, the adapter's in-flight
          record is not yet). In both the adapter answers ``not_in_flight`` and
          the cancel cannot stop the dispatch — the hook records the request on
          the attempt instead, and the post-dispatch accounting keeps
          ``capacity_reusable=False`` because the request may still egress. A
          cancel is never claimed to have stopped something it did not stop.
        - ``provider_cancel_confirmed``: **always ``False``** in this
          milestone — a mock/local cancel is not provider-side proof
          (:data:`PROVIDER_CANCEL_CONFIRMED`).

        Cancelling an unknown or terminal id is a truthful ``not_in_flight``
        no-op: nothing stale is fired at the transport and no release is
        touched.
        """
        rid = str(request_id or "")
        with self._lock:
            attempt = self._outstanding.get(rid)
            if attempt is None:
                # A dispatch still passing the gate stack (reserved, not yet
                # promoted) is cancel-visible too: the request is recorded on
                # the attempt so no egress can follow a cancel unrecorded.
                attempt = self._reserved.get(rid)
        adapter = self._adapter
        if adapter is not None:
            result = adapter.cancel_request(rid)
        else:
            # Nothing was ever dispatched through an adapter: mirror the
            # adapter's not-in-flight shape exactly.
            result = {
                "cancelled": False,
                "request_id": rid,
                "release_latency_s": None,
                "within_budget": True,
                "release_claimed": False,
                "reason": "not_in_flight",
            }
        cancel_requested = False
        if attempt is not None:
            with self._lock:
                alive = self._outstanding.get(rid)
                if alive is None:
                    alive = self._reserved.get(rid)
                if alive is attempt:
                    # Still alive (outstanding, or reserved and passing gates):
                    # record the cancel request on the attempt — even when the
                    # adapter had no record to act on.
                    attempt.cancel_requested = True
                    cancel_requested = True
        return {
            **result,
            "cancel_requested": cancel_requested,
            "provider_cancel_confirmed": PROVIDER_CANCEL_CONFIRMED,
        }

    def status(self) -> dict[str, Any]:
        """Inert observability: wiring facts, gate posture and the pending live
        gates. Carries no credential, no token and no fingerprint — the hook
        never sees a token value (the adapter records only its fingerprint)."""
        derived = self._derived_fleet_policy()
        with self._lock:
            outstanding = sorted(self._outstanding)
            attempt_count = len(self._attempts)
            confirmed_ever = any(a.provider_cancel_confirmed for a in self._attempts)
        return {
            "provider": PROVIDER,
            "hook": HOOK_NAME,
            "default_off": True,
            "mock_transport_only": True,
            "wiring": {
                "transport_wired": self._transport is not None,
                # Same strict predicate as the guard and the adapter-construction
                # re-check: a wired transport that does not declare exactly
                # ``is_live = False`` is *treated as live* (fail closed), so the
                # status reports it as live rather than silently non-live.
                "transport_live": self._transport is not None
                and not self._transport_is_non_live(self._transport),
                "credential_resolver_wired": self._credential_resolver is not None,
                "base_url": self._base_url,
                "fleet_policy_mode": fleet_planner.normalize_rented_node_policy(
                    derived["rented_node_policy"]
                ),
            },
            "outstanding_requests": outstanding,
            "attempts_recorded": attempt_count,
            "provider_cancel_confirmed_ever": confirmed_ever,
            "live_gates_pending": list(LIVE_GATES_PENDING),
        }

    def attempts(self) -> list[dict[str, Any]]:
        """The attempt ledger as JSON-safe dicts (observability only; never
        carries a credential)."""
        with self._lock:
            return [a.as_dict() for a in self._attempts]

    # -- gate stack (all refusals: typed, fail closed, zero egress) -------------

    @staticmethod
    def _transport_is_non_live(transport: Any) -> bool:
        """True only when the transport declares **exactly** ``is_live = False``.

        Fail closed (owner correction, wp-1j5.10): a transport counts as
        non-live only on the exact boolean ``False`` declaration. A missing
        ``is_live``, ``None``, ``0`` or any other value — truthy or falsy — is
        treated as live and refused. The dispatch guard, the adapter-construction
        re-check and ``status()`` all use this one predicate, so the hook never
        fills in a non-live default for a silent transport.
        """
        return getattr(transport, "is_live", None) is False

    def _guard_wiring(self) -> None:
        if self._transport is None:
            raise HookTransportRequired(
                "the RunPod hook requires an explicitly injected transport; it never "
                "constructs one (fail closed, no fallback)",
                code="runpod_hook_transport_required",
            )
        if not self._transport_is_non_live(self._transport):
            raise LiveTransportRefused(
                "the RunPod hook is mock-transport-only: the transport must declare "
                "is_live as exactly False; missing/None/any other value is treated as "
                "live and refused (fail closed, no sockets, no production registration)",
                code="runpod_hook_live_transport_refused",
            )

    def _guard_policy(self, pol: remote_basalt_adapter.RemoteInferencePolicy) -> None:
        # The hook's own gate — independent of, and additive to, the adapter's
        # internal re-check (defence in depth; both run, same conservative rules).
        verdict = remote_basalt_adapter.evaluate_remote_egress_policy(pol)
        if not verdict["allowed"]:
            if verdict["hard_block"]:
                raise remote_basalt_adapter.WorkloadBlocked(verdict["reason"], code=verdict["code"])
            raise remote_basalt_adapter.OptInRequired(verdict["reason"], code=verdict["code"])
        if not remote_basalt_adapter.adapter_enabled(policy=pol, fleet_policy=self._derived_fleet_policy()):
            raise remote_basalt_adapter.RentedNodeUnavailable(
                "rented node is off (hook fleet policy default/derived is off) or not enabled",
                code="rented_node_unavailable",
            )

    def _guard_identity_and_resolver(self, pol: remote_basalt_adapter.RemoteInferencePolicy) -> None:
        if not pol.project_id:
            raise remote_basalt_adapter.CredentialRequired(
                "the RunPod hook requires a trusted authenticated project identity "
                "(policy project_id); missing identity fails closed",
                code="remote_credential_required",
            )
        if self._credential_resolver is None:
            raise remote_basalt_adapter.CredentialRequired(
                "the RunPod hook requires an explicitly injected trusted credential "
                "resolver; missing resolver fails closed (no credential storage read)",
                code="remote_credential_required",
            )

    def _guard_lease_borrow_locked(self, lease: Any) -> None:
        """Refuse a second concurrent borrow of the same caller lease.

        The caller must hold ``self._lock``: the borrow check and the promotion
        to outstanding are ONE atomic critical section (owner fix F1), so two
        simultaneous dispatches can never both pass the check before one
        registers.

        The adapter's own double-booking check compares lease **object
        identity**, which the hook's per-dispatch wrapper would defeat — so the
        hook enforces the invariant itself: one outstanding attempt may hold a
        given inner lease object at a time (identity compared via the attempt's
        recorded ``inner_lease``). A stale lease reused *after* its attempt is
        terminal is fine: the attempt no longer holds it, and each borrow still
        releases exactly once through its own wrapper. A dispatch still
        passing the gate stack (reserved) does not hold the lease — a refused
        attempt never borrows — so only outstanding attempts count here.
        """
        if lease is None:
            return
        for other in self._outstanding.values():
            if other.inner_lease is lease:
                raise remote_basalt_adapter.RemoteBasaltError(
                    f"lease is already borrowed by outstanding request {other.request_id}",
                    code="runpod_hook_lease_in_use",
                )

    # -- attempt finalization (conservative lease accounting boundary) ----------

    def _finalize_refused(self, attempt: HookAttempt, exc: BaseException) -> None:
        """Record a gate-stack refusal: zero egress, lease untouched."""
        code = getattr(exc, "code", None) or type(exc).__name__
        with self._lock:
            attempt.state = STATE_REFUSED
            attempt.error_code = str(code)
            attempt.ended_at = self._now()
            attempt.release_outcome = (
                RELEASE_NOT_BORROWED if attempt.lease_passed else RELEASE_NO_LEASE
            )
            attempt.release_owner = None
            # Nothing egressed, so capacity was never consumed; a lease the
            # hook never borrowed stays with the caller.
            attempt.capacity_reusable = True
            # Identity-checked removal (owner fix F2): this attempt drops only
            # its OWN reservation/registration — never another attempt's row,
            # registration or lease (a refused duplicate under a reused rid
            # must not pop or release the attempt that legitimately holds it).
            if self._reserved.get(attempt.request_id) is attempt:
                del self._reserved[attempt.request_id]
            if self._outstanding.get(attempt.request_id) is attempt:
                del self._outstanding[attempt.request_id]

    def _finalize(
        self,
        attempt: HookAttempt,
        *,
        state: str,
        error_code: str | None,
        wrapper: _RecordingLease | None,
    ) -> None:
        """Record a terminal dispatch outcome and compute the conservative
        capacity verdict. Runs after the adapter call returned/raised, so the
        wrapper's release state is settled (barge-in races are absorbed by the
        wrapper's exactly-once claim)."""
        release_outcome: str
        release_owner: str | None = None
        if wrapper is None:
            release_outcome = RELEASE_NO_LEASE
        else:
            if not wrapper.released:
                # The adapter never borrowed/released (a pre-dispatch refusal,
                # or an anomaly): the hook's fallback performs the single
                # release so the caller's lease is never stranded. A failing
                # fallback release is recorded, never allowed to mask the
                # original outcome.
                try:
                    wrapper.release()
                except Exception:  # noqa: BLE001 - recorded below via wrapper.outcome
                    pass
                release_owner = RELEASE_OWNER_HOOK
            else:
                release_owner = RELEASE_OWNER_ADAPTER
            release_outcome = wrapper.outcome or RELEASE_UNKNOWN

        cancel_requested = attempt.cancel_requested
        with self._lock:
            # A cancel may have been recorded while this finalization ran.
            cancel_requested = cancel_requested or attempt.cancel_requested
            attempt.state = state
            attempt.error_code = error_code
            attempt.ended_at = self._now()
            attempt.cancel_requested = cancel_requested
            attempt.release_outcome = release_outcome
            attempt.release_owner = release_owner
            attempt.capacity_reusable = _capacity_reusable(
                state=state,
                release_outcome=release_outcome,
                cancel_requested=cancel_requested,
            )
            # Identity-checked (owner fix F2): a stale finalization never pops
            # another attempt's registration under a reused rid.
            if self._outstanding.get(attempt.request_id) is attempt:
                del self._outstanding[attempt.request_id]


def _capacity_reusable(*, state: str, release_outcome: str, cancel_requested: bool) -> bool:
    """The conservative boundary: when may a surface treat rented capacity as
    free again? Only on a known-safe outcome.

    - ``cancelled_unconfirmed``: **never** — a mock cancel is not proof the
      remote stopped (:data:`PROVIDER_CANCEL_CONFIRMED` stays False).
    - ``error``: **never** — the egress outcome is unknown.
    - ``completed``: only without a cancel request (the request egressed after
      a cancel was asked for — the hook cannot claim it stopped) and with a
      confirmed (or absent) lease release.
    - ``refused_pre_dispatch``: nothing egressed; a failed/unknown release
      still blocks reuse (the slot lock may be held).

    **Reporting only in this milestone** — the hook is unwired, so no live
    surface consumes this verdict yet; a future Phase 3 lifecycle consumer
    must treat ``False`` as a hard do-not-free signal and ``True`` as
    advisory, never as licence to skip provider-side verification.
    """
    if state in (STATE_CANCELLED, STATE_ERROR):
        return False
    if release_outcome in (RELEASE_FAILED, RELEASE_UNKNOWN):
        return False
    if state == STATE_COMPLETED and cancel_requested:
        return False
    return True