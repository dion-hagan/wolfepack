#!/usr/bin/env python3
"""Hermetic tests for the default-off RunPod provider hook (wp-1j5.10).

Mock-transport only: every test injects a fake transport and a fake trusted
credential resolver. No sockets, no real URLs, no real credentials, no spend,
no production transport registration — the hook refuses all of those by design
and these tests pin the refusals.

Covers, per the wp-1j5.10 brief:
1. Structural default-off: the gate stack (transport present -> transport not
   live -> opt-in/workload -> fleet policy -> project identity -> resolver)
   refuses fail closed with zero egress; the environment can neither enable nor
   aim the hook; caller mappings are never mutated.
2. The happy path through the full wiring: the injected transport sees exactly
   the scrubbed payload plus the resolver-injected credential, and the attempt
   ledger records it truthfully.
3. **Registration-before-send cancel risk** (two deterministic windows):
   - a cancel during ``transport.send`` (the adapter record is live) ->
     cooperative cancel, ``cancelled_unconfirmed``, never provider-side proof;
   - a cancel landing after hook registration but before the adapter's
     in-flight record exists (the blocking-resolver window) -> the adapter has
     nothing to act on, the hook records the request, and the conservative
     accounting boundary keeps capacity non-reusable without claiming the
     cancel stopped anything.
4. The conservative lease accounting boundary: exactly-once release across
   cancel/completion/error/fallback races, truthful ``failed``/``unknown``
   outcomes, no stranded caller lease, double-booking refused.
5. Observability hygiene: ``status()``/``attempts()`` never carry a token, and
   the module imports no ``os``/``socket``/request plumbing at all.
6. Atomic entry (owner fixes F1/F2 on f2cc331): simultaneous same-rid and
   same-lease dispatches serialise under the hook lock, a refused duplicate
   never pops or releases another attempt's registration or lease, cancels in
   either live window are recorded, and a ``RemoteInferencePolicy`` instance
   passes through unchanged while mappings normalise.

Every thread/gate wait is bounded so a regression fails the test instead of
hanging it. Synthetic values only.
"""

from __future__ import annotations

import ast
import collections.abc
import inspect
import json
import os
import pathlib
import sys
import threading
import time
import unittest
from typing import Any
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import remote_basalt_adapter as rba  # noqa: E402
import runpod_hook as hook_mod  # noqa: E402


# --- synthetic fixture values (never real secrets, URLs or hosts) -------------

_FAKE_PROJECT = "proj-hermetic-hook-1"
_FAKE_TOKEN = "fake-test-token-not-a-real-secret-0000"
_ENABLED_FLEET = {"rented_node_policy": "overflow"}
_MESSAGES = [{"role": "user", "content": "hello hermetic"}]


def _policy(**overrides: Any) -> dict[str, Any]:
    """A policy mapping that passes the gate: opted in + trusted project identity."""
    base: dict[str, Any] = {"remote_inference_opt_in": True, "project_id": _FAKE_PROJECT}
    base.update(overrides)
    return base


class _FakeClock:
    """A static monotonic-style clock: deterministic timestamps, zero latency."""

    def __init__(self, start: float = 1000.0) -> None:
        self._start = float(start)

    def __call__(self) -> float:
        return self._start


class _InnerLease:
    """A caller-owned slot-lease fake with a configurable release outcome."""

    def __init__(self, outcome: Any = True) -> None:
        # True (confirmed), False (failed), None (unknown), or an Exception
        # instance (release raises -> recorded failed, swallowed by callers).
        self._outcome = outcome
        self.releases = 0
        self._lock = threading.Lock()

    def release(self) -> Any:
        with self._lock:
            self.releases += 1
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


class _TrustedResolver(rba.TrustedCredentialResolver):
    """The injected trusted credential fake — the only auth source on the wire."""

    def __init__(self, token: str = _FAKE_TOKEN) -> None:
        self._token = token
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def resolve(self, project_id: str) -> rba.TrustedCredential:
        with self._lock:
            self.calls.append(str(project_id))
        return rba.TrustedCredential(project_id=str(project_id), token=self._token)


class _BlockingResolver:
    """A trusted resolver that blocks on a gate before answering.

    Pins the dispatch deterministically inside the adapter's final auth gate —
    **after** the hook registered the attempt and **before** the adapter's
    in-flight record exists: the registration-before-send window.
    """

    def __init__(self, gate: threading.Event, *, timeout: float = 5.0) -> None:
        self._gate = gate
        self._timeout = float(timeout)
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def resolve(self, project_id: str) -> rba.TrustedCredential:
        with self._lock:
            self.calls.append(str(project_id))
        self._gate.wait(self._timeout)  # bounded: a stuck gate fails, never hangs
        return rba.TrustedCredential(project_id=str(project_id), token=_FAKE_TOKEN)


class _LiveTransport(rba.Transport):
    """A live (``is_live=True``) fake — the hook must refuse it at dispatch."""

    is_live = True

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []

    def send(self, **kwargs: Any) -> rba.TransportResponse:
        self.calls.append(kwargs)
        return rba.TransportResponse(status=200, body='{"ok": true}')

    def cancel(self, request_id: str) -> bool:
        self.cancelled.append(str(request_id))
        return True


class _ExplodingTransport(rba.Transport):
    """An inert fake whose ``send`` raises: the egress outcome is unknown."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []

    def send(self, **kwargs: Any) -> rba.TransportResponse:
        self.calls.append(kwargs)
        raise RuntimeError("hermetic transport explosion")

    def cancel(self, request_id: str) -> bool:
        self.cancelled.append(str(request_id))
        return True


class _NoIsLiveTransport:
    """A duck-typed mock transport that never declares ``is_live`` — the shape
    a sloppily written fake has. The hook must fail closed and treat it as
    live: only the *exact* boolean ``False`` declaration is non-live."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.cancelled: list[str] = []

    def send(self, **kwargs: Any) -> rba.TransportResponse:
        self.calls.append(kwargs)
        return rba.TransportResponse(status=200, body='{"ok": true}')

    def cancel(self, request_id: str) -> bool:
        self.cancelled.append(str(request_id))
        return True


def _hook(**kwargs: Any) -> hook_mod.RunPodHook:
    """A fully wired hook by default; each test overrides only what it probes."""
    kwargs.setdefault("transport", rba.MockTransport())
    kwargs.setdefault("credential_resolver", _TrustedResolver())
    kwargs.setdefault("fleet_policy", dict(_ENABLED_FLEET))
    kwargs.setdefault("now_fn", _FakeClock())
    return hook_mod.RunPodHook(**kwargs)


def _spawn_dispatch(hook: hook_mod.RunPodHook, **kwargs: Any) -> tuple[threading.Thread, dict[str, Any]]:
    """Run one ``dispatch_chat`` in a daemon thread; capture the response/exception."""
    box: dict[str, Any] = {}

    def _target() -> None:
        try:
            box["response"] = hook.dispatch_chat(**kwargs)
        except BaseException as exc:  # noqa: BLE001 - tests assert the exact type
            box["exc"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    return thread, box


def _join(thread: threading.Thread, timeout: float = 5.0) -> None:
    thread.join(timeout)
    if thread.is_alive():
        raise AssertionError("dispatch thread did not finish within the bounded timeout")


def _wait_for(predicate: Any, attempts: int = 400) -> bool:
    for _ in range(attempts):
        if predicate():
            return True
        time.sleep(0.005)
    return bool(predicate())


# ---------------------------------------------------------------------------
# Module hygiene: the hook is structurally inert (no env, no sockets, no wiring)
# ---------------------------------------------------------------------------


class TestModuleHygiene(unittest.TestCase):
    def test_hook_module_never_imports_env_socket_or_request_plumbing(self):
        tree = ast.parse(inspect.getsource(hook_mod))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        # No ``os``: the hook can never read an env var, a path or a secret file.
        self.assertNotIn("os", imported)
        # No sockets and no HTTP plumbing: egress only through the injected transport.
        self.assertNotIn("socket", imported)
        self.assertNotIn("urllib.request", imported)
        # URL parsing only (the loopback guard), never request execution.
        self.assertIn("urllib.parse", imported)
        # Not wired into the server, the fleet planner's dispatch or the lifecycle.
        self.assertNotIn("server", imported)
        self.assertNotIn("rented_node_lifecycle", imported)

    def test_provider_cancel_confirmed_is_false_for_the_whole_milestone(self):
        self.assertIs(hook_mod.PROVIDER_CANCEL_CONFIRMED, False)
        self.assertIn("cancel", " ".join(hook_mod.LIVE_GATES_PENDING))


# ---------------------------------------------------------------------------
# Construction guards: inert by construction, loopback-only, fail fast
# ---------------------------------------------------------------------------


class TestConstructionGuards(unittest.TestCase):
    def test_invalid_construction_arguments_raise_value_error(self):
        with self.assertRaises(ValueError):
            hook_mod.RunPodHook(scrub_mode="nonsense")
        with self.assertRaises(ValueError):
            hook_mod.RunPodHook(credential_resolver=42)
        with self.assertRaises(ValueError):
            hook_mod.RunPodHook(fleet_policy=["rented_node_policy"])

        class _HalfTransport:
            def send(self, **kwargs: Any) -> rba.TransportResponse:  # pragma: no cover
                raise AssertionError("never sent")

        with self.assertRaises(ValueError):
            hook_mod.RunPodHook(transport=_HalfTransport())

    def test_non_loopback_base_url_is_refused_at_construction(self):
        # ``.invalid`` is RFC 2606 reserved — never a real host. The hook is
        # mock-transport-only: a real endpoint is a live-gate decision, not a
        # construction argument.
        for bad in (
            "https://rented-5090.example.invalid",
            "http://192.168.1.5:8085",
            "ftp://localhost",
            "",
            None,
        ):
            with self.subTest(base_url=bad):
                with self.assertRaises(ValueError):
                    hook_mod.RunPodHook(base_url=bad)

    def test_loopback_base_urls_are_accepted_and_normalized(self):
        self.assertEqual(
            hook_mod.RunPodHook(base_url="http://localhost:9/").status()["wiring"]["base_url"],
            "http://localhost:9",
        )
        self.assertEqual(
            hook_mod.RunPodHook(base_url="http://[::1]:8085").status()["wiring"]["base_url"],
            "http://[::1]:8085",
        )
        self.assertEqual(
            hook_mod.RunPodHook().status()["wiring"]["base_url"],
            hook_mod.DEFAULT_BASE_URL,
        )


# ---------------------------------------------------------------------------
# The default-off gate stack: every missing piece refuses, zero egress
# ---------------------------------------------------------------------------


class TestDefaultOffGateStack(unittest.TestCase):
    def test_missing_transport_refuses_and_never_builds_production(self):
        def _tripwire(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the hook must never construct UrllibTransport")

        hook = hook_mod.RunPodHook(
            credential_resolver=_TrustedResolver(),
            fleet_policy=dict(_ENABLED_FLEET),
            now_fn=_FakeClock(),
        )
        with mock.patch.object(rba, "UrllibTransport", _tripwire):
            with self.assertRaises(hook_mod.HookTransportRequired):
                hook.dispatch_chat(messages=_MESSAGES, policy=_policy())
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "refused_pre_dispatch")
        self.assertEqual(attempt["error_code"], "runpod_hook_transport_required")
        self.assertTrue(attempt["capacity_reusable"])  # zero egress
        self.assertIsNone(hook._adapter)  # the wrapped adapter was never built

    def test_live_transport_is_refused_at_dispatch(self):
        transport = _LiveTransport()
        hook = _hook(transport=transport)
        with self.assertRaises(hook_mod.LiveTransportRefused):
            hook.dispatch_chat(messages=_MESSAGES, policy=_policy())
        self.assertEqual(transport.calls, [])
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "refused_pre_dispatch")
        self.assertEqual(attempt["error_code"], "runpod_hook_live_transport_refused")
        wiring = hook.status()["wiring"]
        self.assertTrue(wiring["transport_wired"])
        self.assertTrue(wiring["transport_live"])

    def test_policy_gates_refuse_before_egress_and_leave_lease_untouched(self):
        transport = rba.MockTransport()
        hook = _hook(transport=transport)
        lease = _InnerLease()
        cases = (
            (None, rba.OptInRequired, "opt_in_required"),  # no policy at all: default deny
            (_policy(remote_inference_opt_in=False), rba.OptInRequired, "opt_in_required"),
            (_policy(human_only=True), rba.WorkloadBlocked, "human_only_project"),
            (_policy(workload_class="p0"), rba.WorkloadBlocked, "hard_blocked_workload"),
            (_policy(private=True, commercial=True), rba.WorkloadBlocked, "private_commercial_repo"),
        )
        for pol, exc_type, code in cases:
            with self.subTest(code=code):
                with self.assertRaises(exc_type) as cm:
                    hook.dispatch_chat(messages=_MESSAGES, policy=pol, lease=lease)
                self.assertEqual(cm.exception.code, code)
        self.assertEqual(transport.calls, [])
        # Every refusal is recorded, nothing egressed, and the caller's lease
        # was never borrowed (the hook refused before the wrapper existed).
        self.assertEqual(len(hook.attempts()), len(cases))
        for attempt in hook.attempts():
            self.assertEqual(attempt["state"], "refused_pre_dispatch")
            self.assertEqual(attempt["release_outcome"], "not_borrowed")
            self.assertTrue(attempt["capacity_reusable"])
        self.assertEqual(lease.releases, 0)

    def test_fleet_gate_defaults_off_and_reads_garbled_as_off(self):
        transport = rba.MockTransport()
        # Structural default-off: an absent key is filled with an explicit
        # ``off`` in the hook's own copy — the host env is never consulted.
        for fleet in (
            None,
            {},
            {"rented_node_policy": "garbled"},
            {"rented_node_policy": None},
            {"rented_node_policy": "off"},
            {"rented_node_policy": "OFF "},
        ):
            with self.subTest(fleet=fleet):
                hook = _hook(transport=transport, fleet_policy=fleet)
                with self.assertRaises(rba.RentedNodeUnavailable):
                    hook.dispatch_chat(messages=_MESSAGES, policy=_policy())
        self.assertEqual(transport.calls, [])
        # A known non-off fleet policy opens the gate.
        hook = _hook(transport=transport, fleet_policy={"rented_node_policy": "parallel"})
        hook.dispatch_chat(messages=_MESSAGES, policy=_policy())
        self.assertEqual(len(transport.calls), 1)

    def test_environment_can_neither_enable_nor_aim_the_hook(self):
        sentinel_key = "rpa_SENTINELSENTINEL0000"
        sentinel_url = "https://sentinel-endpoint.invalid"
        with mock.patch.dict(
            os.environ,
            {
                "WOLFEPACK_RENTED_NODE_POLICY": "overflow",
                "RUNPOD_API_KEY": sentinel_key,
                "WOLFEPACK_RENTED_BASALT_URL": sentinel_url,
            },
        ):
            transport = rba.MockTransport()
            # Env says overflow; the hook's derived fleet key says off: the
            # present key decides, so the env never re-enables the hook.
            hook = _hook(transport=transport, fleet_policy=None)
            with self.assertRaises(rba.RentedNodeUnavailable):
                hook.dispatch_chat(messages=_MESSAGES, policy=_policy())
            # Fully wired: the wire still uses the loopback default endpoint and
            # the resolver's synthetic token — never an env URL or env credential.
            hook2 = _hook(transport=transport)
            hook2.dispatch_chat(messages=_MESSAGES, policy=_policy())
            call = transport.calls[-1]
            self.assertTrue(call["url"].startswith(hook_mod.DEFAULT_BASE_URL))
            self.assertNotIn(sentinel_url, call["url"])
            self.assertEqual(call["headers"]["Authorization"], f"Bearer {_FAKE_TOKEN}")
            self.assertNotIn(sentinel_key, call["headers"].get("Authorization", ""))


class TestIdentityAndResolverGates(unittest.TestCase):
    def test_missing_project_identity_fails_closed(self):
        transport = rba.MockTransport()
        hook = _hook(transport=transport)
        lease = _InnerLease()
        with self.assertRaises(rba.CredentialRequired) as cm:
            hook.dispatch_chat(
                messages=_MESSAGES,
                policy={"remote_inference_opt_in": True},  # no project_id
                lease=lease,
            )
        self.assertEqual(cm.exception.code, "remote_credential_required")
        self.assertEqual(transport.calls, [])
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "refused_pre_dispatch")
        self.assertEqual(attempt["release_outcome"], "not_borrowed")
        self.assertEqual(lease.releases, 0)

    def test_missing_resolver_fails_closed(self):
        transport = rba.MockTransport()
        hook = _hook(transport=transport, credential_resolver=None)
        with self.assertRaises(rba.CredentialRequired):
            hook.dispatch_chat(messages=_MESSAGES, policy=_policy())
        self.assertEqual(transport.calls, [])
        self.assertEqual(hook.attempts()[-1]["error_code"], "remote_credential_required")

    def test_resolver_failures_refuse_before_egress_without_leaking(self):
        transport = rba.MockTransport()

        # A wrong-project credential is never injected (adapter mismatch gate).
        hook = _hook(
            transport=transport,
            credential_resolver=lambda pid: rba.TrustedCredential(
                project_id="proj-someone-else", token=_FAKE_TOKEN
            ),
        )
        lease = _InnerLease()
        with self.assertRaises(rba.CredentialMismatch):
            hook.dispatch_chat(messages=_MESSAGES, policy=_policy(), lease=lease)
        self.assertEqual(transport.calls, [])
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "refused_pre_dispatch")
        self.assertEqual(attempt["error_code"], "remote_credential_mismatch")
        # The refusal happened before the adapter borrowed: the hook's fallback
        # performed the single release — the caller's lease is never stranded.
        self.assertEqual(lease.releases, 1)
        self.assertEqual(attempt["release_owner"], "hook_pre_dispatch")

        # A resolver returning None fails closed.
        hook = _hook(transport=transport, credential_resolver=lambda pid: None)
        with self.assertRaises(rba.CredentialUnavailable):
            hook.dispatch_chat(messages=_MESSAGES, policy=_policy())

        # A resolver raising never leaks its exception text (which may carry
        # the very secret it was fetching).
        def _exploding_resolver(pid: str) -> Any:
            raise RuntimeError(f"vault unreachable for {_FAKE_TOKEN}")

        hook = _hook(transport=transport, credential_resolver=_exploding_resolver)
        with self.assertRaises(rba.CredentialUnavailable) as cm:
            hook.dispatch_chat(messages=_MESSAGES, policy=_policy())
        self.assertNotIn(_FAKE_TOKEN, str(cm.exception))
        self.assertEqual(transport.calls, [])


# ---------------------------------------------------------------------------
# The happy path: full wiring egresses exactly once, truthfully recorded
# ---------------------------------------------------------------------------


class TestHappyPath(unittest.TestCase):
    def test_fully_wired_dispatch_egresses_once_and_accounts_cleanly(self):
        transport = rba.MockTransport()
        resolver = _TrustedResolver()
        hook = _hook(transport=transport, credential_resolver=resolver)
        lease = _InnerLease()
        response = hook.dispatch_chat(
            messages=_MESSAGES,
            policy=_policy(),
            session_id="s-1",
            prefix="p-1",
            extra_headers={"OpenAI-Organization": "org-hermetic-1"},
            request_id="happy-1",
            lease=lease,
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], hook_mod.DEFAULT_BASE_URL + "/v1/chat/completions")
        # The credential reached the wire only through the injected resolver.
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {_FAKE_TOKEN}")
        self.assertEqual(resolver.calls, [_FAKE_PROJECT])
        self.assertEqual(call["headers"]["OpenAI-Organization"], "org-hermetic-1")
        self.assertIn(rba.HEADER_SESSION_KEY, call["headers"])
        self.assertIn(rba.HEADER_PREFIX_KEY, call["headers"])
        body = json.loads(call["body"])
        self.assertEqual(body["model"], "qwen4-35b-a3b")
        self.assertEqual(body["messages"], _MESSAGES)
        # The attempt ledger: completed, confirmed release by the adapter,
        # capacity reusable (known-safe outcome, no cancel requested).
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["request_id"], "happy-1")
        self.assertEqual(attempt["project_id"], _FAKE_PROJECT)
        self.assertEqual(attempt["state"], "completed")
        self.assertIsNone(attempt["error_code"])
        self.assertFalse(attempt["cancel_requested"])
        self.assertFalse(attempt["provider_cancel_confirmed"])
        self.assertTrue(attempt["capacity_reusable"])
        self.assertEqual(attempt["release_outcome"], "confirmed")
        self.assertEqual(attempt["release_owner"], "adapter")
        self.assertEqual(lease.releases, 1)
        # Terminal: nothing outstanding, a late cancel fires nothing.
        self.assertEqual(hook.status()["outstanding_requests"], [])
        result = hook.cancel("happy-1")
        self.assertFalse(result["cancelled"])
        self.assertEqual(result["reason"], "not_in_flight")
        self.assertEqual(transport.cancelled, [])

    def test_no_lease_dispatch_records_no_lease_and_stays_reusable(self):
        hook = _hook(transport=rba.MockTransport())
        hook.dispatch_chat(messages=_MESSAGES, policy=_policy())
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "completed")
        self.assertEqual(attempt["release_outcome"], "no_lease")
        self.assertIsNone(attempt["release_owner"])
        self.assertTrue(attempt["capacity_reusable"])

    def test_generated_request_ids_are_unique_and_normalised(self):
        hook = _hook(transport=rba.MockTransport())
        hook.dispatch_chat(messages=_MESSAGES, policy=_policy(), request_id="   ")
        hook.dispatch_chat(messages=_MESSAGES, policy=_policy())
        rids = [a["request_id"] for a in hook.attempts()]
        self.assertTrue(rids[0].startswith("rph-"))
        self.assertNotEqual(rids[0], rids[1])
        self.assertEqual(len(set(rids)), 2)

    def test_caller_mappings_are_never_mutated(self):
        transport = rba.MockTransport()
        hook = _hook(transport=transport)
        policy = _policy()
        policy_before = dict(policy)
        fleet = dict(_ENABLED_FLEET)
        messages = [dict(m) for m in _MESSAGES]
        hook.dispatch_chat(messages=messages, policy=policy)
        self.assertEqual(policy, policy_before)
        self.assertEqual(fleet, _ENABLED_FLEET)
        self.assertEqual(messages, _MESSAGES)
        # The hook's derived copy carries the fleet decision; the status reports it.
        self.assertEqual(hook.status()["wiring"]["fleet_policy_mode"], "overflow")

    def test_disallowed_extra_header_is_refused_by_the_adapter_gate(self):
        transport = rba.MockTransport()
        hook = _hook(transport=transport)
        with self.assertRaises(rba.HeaderNotAllowed):
            hook.dispatch_chat(
                messages=_MESSAGES,
                policy=_policy(),
                extra_headers={"X-Evil-Header": "hermetic"},
            )
        self.assertEqual(transport.calls, [])
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "refused_pre_dispatch")
        self.assertEqual(attempt["error_code"], "remote_header_not_allowed")


# ---------------------------------------------------------------------------
# Cancellation: the registration-before-send windows, conservatively accounted
# ---------------------------------------------------------------------------


class TestCancelDuringSendWindow(unittest.TestCase):
    """A cancel that lands while ``transport.send`` is in flight: the adapter
    record is live, so the cancel fires cooperatively — but a mock cancel is
    never provider-side proof, and capacity stays non-reusable."""

    def test_cancel_during_send_is_unconfirmed_and_accounts_conservatively(self):
        transport = rba.MockTransport(delay_s=5.0)
        hook = _hook(transport=transport)
        lease = _InnerLease()
        thread, box = _spawn_dispatch(
            hook, messages=_MESSAGES, policy=_policy(), request_id="win-b-1", lease=lease
        )
        self.assertTrue(_wait_for(lambda: len(transport.calls) == 1))
        result = hook.cancel("win-b-1")
        self.assertTrue(result["cancelled"])
        self.assertTrue(result["release_claimed"])  # this cancel performed the release
        self.assertTrue(result["within_budget"])
        self.assertEqual(result["release_latency_s"], 0.0)  # deterministic fake clock
        self.assertTrue(result["cancel_requested"])
        self.assertFalse(result["provider_cancel_confirmed"])
        _join(thread)
        self.assertIsInstance(box.get("exc"), rba.RequestCancelled)
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "cancelled_unconfirmed")
        self.assertEqual(attempt["error_code"], "remote_request_cancelled")
        self.assertTrue(attempt["cancel_requested"])
        self.assertFalse(attempt["provider_cancel_confirmed"])
        # Conservative boundary: the remote may still be running — capacity is
        # not declared reusable, and the lease was released exactly once (by
        # the cancel path; the dispatch's error path found the claim taken).
        self.assertFalse(attempt["capacity_reusable"])
        self.assertEqual(attempt["release_outcome"], "confirmed")
        self.assertEqual(attempt["release_owner"], "adapter")
        self.assertEqual(lease.releases, 1)
        self.assertEqual(transport.cancelled, ["win-b-1"])
        self.assertEqual(hook.status()["outstanding_requests"], [])


class TestCancelRegistrationBeforeSendWindow(unittest.TestCase):
    """The registration-before-send cancel risk (wp-1j5.10): a cancel lands
    after the hook registered the attempt but before the adapter's in-flight
    record exists. The adapter has nothing to act on; the hook records the
    request truthfully and the accounting stays conservative — the dispatch
    may still egress, and nothing claims the cancel stopped it."""

    def test_cancel_before_adapter_registration_is_recorded_and_conservative(self):
        gate = threading.Event()
        resolver = _BlockingResolver(gate)
        transport = rba.MockTransport()
        hook = _hook(transport=transport, credential_resolver=resolver)
        lease = _InnerLease()
        thread, box = _spawn_dispatch(
            hook, messages=_MESSAGES, policy=_policy(), request_id="win-a-1", lease=lease
        )
        # The dispatch is pinned inside the resolver: hook attempt registered
        # and outstanding; the adapter's in-flight record does not exist yet.
        self.assertTrue(_wait_for(lambda: len(resolver.calls) == 1))
        self.assertEqual(resolver.calls, [_FAKE_PROJECT])
        self.assertEqual(hook.status()["outstanding_requests"], ["win-a-1"])

        result = hook.cancel("win-a-1")
        self.assertFalse(result["cancelled"])
        self.assertEqual(result["reason"], "not_in_flight")  # nothing to act on at the adapter yet
        self.assertTrue(result["cancel_requested"])  # the hook recorded the request
        self.assertFalse(result["provider_cancel_confirmed"])  # never claimed

        gate.set()
        _join(thread)
        self.assertNotIn("exc", box)
        self.assertEqual(box["response"].status, 200)
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "completed")
        self.assertTrue(attempt["cancel_requested"])
        self.assertFalse(attempt["provider_cancel_confirmed"])
        # Conservative boundary: the request egressed after a cancel was asked
        # for, so capacity is NOT declared reusable — the hook does not claim
        # the cancel stopped anything it never saw.
        self.assertFalse(attempt["capacity_reusable"])
        self.assertEqual(attempt["release_outcome"], "confirmed")
        self.assertEqual(attempt["release_owner"], "adapter")
        self.assertEqual(lease.releases, 1)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.cancelled, [])  # no stale cancel fired at the transport
        self.assertEqual(hook.status()["outstanding_requests"], [])
        self.assertFalse(hook.status()["provider_cancel_confirmed_ever"])

    def test_cancel_of_unknown_or_late_request_fires_nothing(self):
        transport = rba.MockTransport()
        hook = _hook(transport=transport)
        # Never dispatched: no adapter, no record — a truthful no-op.
        result = hook.cancel("never-seen")
        self.assertFalse(result["cancelled"])
        self.assertEqual(result["reason"], "not_in_flight")
        self.assertFalse(result["cancel_requested"])
        self.assertFalse(result["provider_cancel_confirmed"])
        self.assertEqual(transport.cancelled, [])
        # After completion the attempt is no longer outstanding and the adapter
        # record is gone: a late cancel fires nothing stale at the transport.
        hook.dispatch_chat(messages=_MESSAGES, policy=_policy(), request_id="done-1")
        result = hook.cancel("done-1")
        self.assertFalse(result["cancelled"])
        self.assertEqual(result["reason"], "not_in_flight")
        self.assertFalse(result["cancel_requested"])
        self.assertEqual(transport.cancelled, [])


# ---------------------------------------------------------------------------
# The conservative lease accounting boundary
# ---------------------------------------------------------------------------


class TestLeaseAccounting(unittest.TestCase):
    def test_unconfirmed_release_outcomes_block_capacity_reuse(self):
        transport = rba.MockTransport()
        hook = _hook(transport=transport)
        cases = (
            (False, "failed"),
            (None, "unknown"),
            (RuntimeError("hermetic release boom"), "failed"),
        )
        for outcome, expected in cases:
            with self.subTest(outcome=outcome):
                lease = _InnerLease(outcome=outcome)
                response = hook.dispatch_chat(messages=_MESSAGES, policy=_policy(), lease=lease)
                self.assertEqual(response.status, 200)
                attempt = hook.attempts()[-1]
                self.assertEqual(attempt["state"], "completed")
                # Truthful: a False/raise/None release is recorded failed/unknown,
                # never swallowed silently — and capacity is not declared reusable.
                self.assertEqual(attempt["release_outcome"], expected)
                self.assertFalse(attempt["capacity_reusable"])
                self.assertEqual(attempt["release_owner"], "adapter")
                self.assertEqual(lease.releases, 1)  # attempted exactly once

    def test_pre_dispatch_refusal_releases_caller_lease_via_hook_fallback(self):
        transport = rba.MockTransport()
        hook = _hook(transport=transport)
        lease = _InnerLease()
        with self.assertRaises(rba.SecretDetected) as cm:
            hook.dispatch_chat(
                messages=[{"role": "user", "content": "leak sk-HERMETIC0123456789abcdef in body"}],
                policy=_policy(),
                lease=lease,
            )
        self.assertEqual(cm.exception.code, "remote_secret_detected")
        self.assertEqual(transport.calls, [])  # the scrubber refused before egress
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "refused_pre_dispatch")
        self.assertEqual(attempt["error_code"], "remote_secret_detected")
        # The adapter refused before borrowing: the hook's fallback performed
        # the single release so the caller's lease is never stranded, and a
        # clean confirmed release keeps capacity reusable (nothing egressed).
        self.assertEqual(attempt["release_outcome"], "confirmed")
        self.assertEqual(attempt["release_owner"], "hook_pre_dispatch")
        self.assertTrue(attempt["capacity_reusable"])
        self.assertEqual(lease.releases, 1)

    def test_same_lease_cannot_back_two_concurrent_dispatches(self):
        gate = threading.Event()
        resolver = _BlockingResolver(gate)
        hook = _hook(transport=rba.MockTransport(), credential_resolver=resolver)
        lease = _InnerLease()
        thread_a, box_a = _spawn_dispatch(
            hook, messages=_MESSAGES, policy=_policy(), request_id="dbl-a", lease=lease
        )
        self.assertTrue(_wait_for(lambda: len(resolver.calls) == 1))
        # B offers the same inner lease while A's attempt is outstanding: the
        # hook's borrow guard refuses (the adapter's own object-identity check
        # would be defeated by the per-dispatch wrappers).
        thread_b, box_b = _spawn_dispatch(
            hook, messages=_MESSAGES, policy=_policy(), request_id="dbl-b", lease=lease
        )
        _join(thread_b)
        self.assertIsInstance(box_b.get("exc"), rba.RemoteBasaltError)
        self.assertEqual(box_b["exc"].code, "runpod_hook_lease_in_use")
        ledger = {a["request_id"]: a for a in hook.attempts()}
        self.assertEqual(ledger["dbl-b"]["state"], "refused_pre_dispatch")
        self.assertEqual(ledger["dbl-b"]["release_outcome"], "not_borrowed")
        self.assertEqual(lease.releases, 0)  # B never touched the lease
        gate.set()
        _join(thread_a)
        self.assertNotIn("exc", box_a)
        # Once A is terminal the same lease is reusable: each borrow still
        # releases exactly once through its own wrapper.
        thread_c, box_c = _spawn_dispatch(
            hook, messages=_MESSAGES, policy=_policy(), request_id="dbl-c", lease=lease
        )
        _join(thread_c)
        self.assertNotIn("exc", box_c)
        self.assertEqual(lease.releases, 2)

    def test_duplicate_outstanding_request_id_refuses_before_registration(self):
        gate = threading.Event()
        resolver = _BlockingResolver(gate)
        hook = _hook(transport=rba.MockTransport(), credential_resolver=resolver)
        thread_a, box_a = _spawn_dispatch(hook, messages=_MESSAGES, policy=_policy(), request_id="dup-rid")
        self.assertTrue(_wait_for(lambda: len(resolver.calls) == 1))
        thread_b, box_b = _spawn_dispatch(hook, messages=_MESSAGES, policy=_policy(), request_id="dup-rid")
        _join(thread_b)
        self.assertIsInstance(box_b.get("exc"), hook_mod.HookRequestIdInUse)
        # Refused before any attempt existed: the ledger holds only A.
        self.assertEqual(len(hook.attempts()), 1)
        gate.set()
        _join(thread_a)
        self.assertNotIn("exc", box_a)
        # Once A is terminal the id is reusable (the stale-rid poison window
        # stays closed by the adapter's own terminal-record fix).
        thread_c, box_c = _spawn_dispatch(hook, messages=_MESSAGES, policy=_policy(), request_id="dup-rid")
        _join(thread_c)
        self.assertNotIn("exc", box_c)
        self.assertEqual(len(hook.attempts()), 2)


# ---------------------------------------------------------------------------
# Owner fixes F1/F2 (wp-1j5.10, on f2cc331): atomic rid reservation and lease
# borrow under the hook lock, identity-safe finalization, cancel visibility in
# both live windows, and RemoteInferencePolicy instance pass-through
# ---------------------------------------------------------------------------


class _BlockingPolicyMapping(collections.abc.Mapping):
    """A policy mapping whose first ``get`` blocks on events.

    Pins one dispatcher deterministically between its atomic rid reservation
    and its promotion: the hook has claimed the id (so a duplicate must be
    refused by the reservation) but has not reached the gate stack yet.
    """

    def __init__(self, *, entered: threading.Event, release: threading.Event, timeout: float = 5.0):
        self._data = _policy()
        self._entered = entered
        self._release = release
        self._timeout = float(timeout)
        self._seen: set[int] = set()
        self._lock = threading.Lock()

    def get(self, key: Any, default: Any = None) -> Any:
        tid = threading.get_ident()
        with self._lock:
            first = tid not in self._seen
            self._seen.add(tid)
        if first:
            self._entered.set()
            # Bounded: a stuck gate fails the test instead of hanging it.
            self._release.wait(self._timeout)
        return self._data.get(key, default)

    def __getitem__(self, key: Any) -> Any:
        return self._data[key]

    def __len__(self) -> int:
        return len(self._data)

    def __iter__(self) -> Any:
        return iter(self._data)


class _BarrierPolicyMapping(collections.abc.Mapping):
    """A policy mapping that pins EVERY dispatcher's first ``get`` on a barrier.

    Holds all ``parties`` concurrent dispatches deterministically between
    reservation and promotion, so the lease borrow + promotion race is
    exercised exactly — not by timing luck.
    """

    def __init__(self, *, parties: int, timeout: float = 5.0):
        self._data = _policy()
        self._barrier = threading.Barrier(parties, timeout=timeout)
        self._seen: set[int] = set()
        self._lock = threading.Lock()

    def get(self, key: Any, default: Any = None) -> Any:
        tid = threading.get_ident()
        with self._lock:
            first = tid not in self._seen
            self._seen.add(tid)
        if first:
            self._barrier.wait()
        return self._data.get(key, default)

    def __getitem__(self, key: Any) -> Any:
        return self._data[key]

    def __len__(self) -> int:
        return len(self._data)

    def __iter__(self) -> Any:
        return iter(self._data)


class TestAtomicRidReservation(unittest.TestCase):
    """Owner fix F1 (same-rid): the uniqueness check and registration are one
    atomic critical section — a simultaneous duplicate is refused by the
    reservation, and the refusal never pops, releases or otherwise touches the
    winner's ledger row, registration or lease."""

    def test_simultaneous_same_rid_duplicate_is_refused_without_touching_the_winner(self):
        entered = threading.Event()
        release = threading.Event()
        slow_policy = _BlockingPolicyMapping(entered=entered, release=release)
        transport = rba.MockTransport()
        hook = _hook(transport=transport)
        lease = _InnerLease()
        thread_a, box_a = _spawn_dispatch(
            hook, messages=_MESSAGES, policy=slow_policy, request_id="race-rid", lease=lease
        )
        # A is pinned between its atomic reservation and promotion.
        self.assertTrue(entered.wait(5.0), "winner never reached policy normalisation")
        # A cancel landing in the GATE window is cancel-visible: recorded on
        # the reserved attempt (the adapter has no record — nothing egressed).
        result = hook.cancel("race-rid")
        self.assertEqual(result["reason"], "not_in_flight")
        self.assertTrue(result["cancel_requested"])
        self.assertFalse(result["provider_cancel_confirmed"])
        # B offers the SAME rid and the SAME inner lease while A holds the
        # reservation: refused by the atomic claim — without touching A.
        thread_b, box_b = _spawn_dispatch(
            hook, messages=_MESSAGES, policy=_policy(), request_id="race-rid", lease=lease
        )
        _join(thread_b)
        self.assertIsInstance(box_b.get("exc"), hook_mod.HookRequestIdInUse)
        self.assertEqual(box_b["exc"].code, "runpod_hook_request_id_in_use")
        self.assertEqual(len(hook.attempts()), 1)  # B never appended a ledger row
        self.assertEqual(lease.releases, 0)  # B never touched the winner's lease
        release.set()
        _join(thread_a)
        self.assertNotIn("exc", box_a)
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["request_id"], "race-rid")
        self.assertEqual(attempt["state"], "completed")
        # The gate-window cancel was recorded: the dispatch egressed after a
        # cancel was asked for, so capacity stays non-reusable (conservative).
        self.assertTrue(attempt["cancel_requested"])
        self.assertFalse(attempt["capacity_reusable"])
        self.assertEqual(lease.releases, 1)  # exactly once, by the winner's path
        self.assertEqual(len(transport.calls), 1)  # the duplicate never egressed
        self.assertEqual(hook.status()["outstanding_requests"], [])


class TestAtomicLeaseBorrow(unittest.TestCase):
    """Owner fix F1 (inner-lease): the borrow check and promotion are one
    atomic critical section — of N simultaneous same-lease dispatches exactly
    one wins, the rest are refused, and the caller's lease is released exactly
    once."""

    def test_simultaneous_same_lease_exactly_one_winner_and_one_release(self):
        gate = threading.Event()
        resolver = _BlockingResolver(gate)
        transport = rba.MockTransport()
        hook = _hook(transport=transport, credential_resolver=resolver)
        lease = _InnerLease()
        barrier_policy = _BarrierPolicyMapping(parties=3)
        rids = ("lease-a", "lease-b", "lease-c")
        threads: list[threading.Thread] = []
        boxes: list[dict[str, Any]] = []
        for rid in rids:
            thread, box = _spawn_dispatch(
                hook, messages=_MESSAGES, policy=barrier_policy, request_id=rid, lease=lease
            )
            threads.append(thread)
            boxes.append(box)
        # All three are pinned on the barrier between reservation and
        # promotion; then they serialise on the atomic borrow+promotion step.
        def _states() -> dict[str, Any]:
            return {a["request_id"]: a["state"] for a in hook.attempts()}

        self.assertTrue(
            _wait_for(lambda: sum(1 for s in _states().values() if s == "refused_pre_dispatch") == 2)
        )
        states = _states()
        winners = [rid for rid in rids if states[rid] is None]
        self.assertEqual(len(winners), 1, "exactly one dispatch may win the shared lease")
        winner = winners[0]
        ledger = {a["request_id"]: a for a in hook.attempts()}
        self.assertEqual(hook.status()["outstanding_requests"], [winner])
        for rid in rids:
            if rid == winner:
                continue
            self.assertEqual(ledger[rid]["error_code"], "runpod_hook_lease_in_use")
            self.assertEqual(ledger[rid]["release_outcome"], "not_borrowed")
            self.assertTrue(ledger[rid]["capacity_reusable"])  # nothing egressed
        self.assertEqual(lease.releases, 0)  # no loser touched it; the winner is mid-flight
        # Cancel visibility on the winner: registration-before-send window —
        # the adapter's in-flight record does not exist yet (pinned in resolver).
        result = hook.cancel(winner)
        self.assertEqual(result["reason"], "not_in_flight")
        self.assertTrue(result["cancel_requested"])
        self.assertFalse(result["provider_cancel_confirmed"])
        # A loser's terminal rid: a cancel fires nothing and records nothing.
        loser = next(rid for rid in rids if rid != winner)
        late = hook.cancel(loser)
        self.assertEqual(late["reason"], "not_in_flight")
        self.assertFalse(late["cancel_requested"])
        gate.set()
        for thread in threads:
            _join(thread)
        winner_box = boxes[rids.index(winner)]
        self.assertNotIn("exc", winner_box)
        self.assertEqual(winner_box["response"].status, 200)
        attempt = next(a for a in hook.attempts() if a["request_id"] == winner)
        self.assertEqual(attempt["state"], "completed")
        self.assertTrue(attempt["cancel_requested"])
        # Conservative boundary: the winner egressed after a cancel was asked
        # for, so capacity stays non-reusable; the shared lease was released
        # exactly once (by the winner) and no second dispatch ever egressed.
        self.assertFalse(attempt["capacity_reusable"])
        self.assertEqual(lease.releases, 1)
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.cancelled, [])
        self.assertEqual(hook.status()["outstanding_requests"], [])


class TestPolicyInstancePassThrough(unittest.TestCase):
    """Owner fix F2 (declared contract): a ``RemoteInferencePolicy`` instance
    passes through unchanged; mappings still normalise. Pre-fix, every input
    went through ``from_mapping``, which turns a non-Mapping into an empty
    policy — the instance was refused at the gates despite the signature."""

    def test_policy_instance_passes_through_unchanged_and_mapping_normalises(self):
        transport = rba.MockTransport()
        resolver = _TrustedResolver()
        hook = _hook(transport=transport, credential_resolver=resolver)
        pol = rba.RemoteInferencePolicy(remote_inference_opt_in=True, project_id=_FAKE_PROJECT)
        response = hook.dispatch_chat(messages=_MESSAGES, policy=pol, request_id="inst-1")
        self.assertEqual(response.status, 200)
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "completed")
        self.assertEqual(attempt["project_id"], _FAKE_PROJECT)
        self.assertEqual(resolver.calls, [_FAKE_PROJECT])
        call = transport.calls[0]
        self.assertEqual(call["url"], hook_mod.DEFAULT_BASE_URL + "/v1/chat/completions")
        self.assertEqual(call["headers"]["Authorization"], f"Bearer {_FAKE_TOKEN}")
        # The frozen instance is untouched: same fields, same identity.
        self.assertTrue(pol.remote_inference_opt_in)
        self.assertEqual(pol.project_id, _FAKE_PROJECT)
        # A mapping input still normalises through from_mapping.
        hook2 = _hook(transport=transport)
        response2 = hook2.dispatch_chat(messages=_MESSAGES, policy=_policy(), request_id="map-1")
        self.assertEqual(response2.status, 200)
        self.assertEqual(len(transport.calls), 2)
        # An instance that has not opted in still fails closed through the gates.
        hook3 = _hook()
        with self.assertRaises(rba.OptInRequired):
            hook3.dispatch_chat(
                messages=_MESSAGES, policy=rba.RemoteInferencePolicy(), request_id="inst-off"
            )
        refused = hook3.attempts()[-1]
        self.assertEqual(refused["state"], "refused_pre_dispatch")
        self.assertEqual(refused["error_code"], "opt_in_required")
        self.assertEqual(len(hook3.attempts()), 1)


# ---------------------------------------------------------------------------
# Error accounting and observability hygiene
# ---------------------------------------------------------------------------


class TestErrorAccounting(unittest.TestCase):
    def test_transport_explosion_is_an_error_state_with_conservative_accounting(self):
        transport = _ExplodingTransport()
        hook = _hook(transport=transport)
        lease = _InnerLease()
        with self.assertRaises(RuntimeError):
            hook.dispatch_chat(messages=_MESSAGES, policy=_policy(), request_id="err-1", lease=lease)
        attempt = hook.attempts()[-1]
        self.assertEqual(attempt["state"], "error")
        self.assertEqual(attempt["error_code"], "RuntimeError")
        # The egress outcome is unknown: capacity is not declared reusable.
        self.assertFalse(attempt["capacity_reusable"])
        # The adapter's error path still released the borrowed lease exactly
        # once — the caller's lease is never stranded by an error.
        self.assertEqual(attempt["release_outcome"], "confirmed")
        self.assertEqual(attempt["release_owner"], "adapter")
        self.assertEqual(lease.releases, 1)
        self.assertEqual(transport.cancelled, [])


class TestLedgerAndStatus(unittest.TestCase):
    def test_status_and_attempts_are_observable_and_credential_free(self):
        hook = _hook(transport=rba.MockTransport())
        hook.dispatch_chat(messages=_MESSAGES, policy=_policy())
        status = hook.status()
        self.assertEqual(status["provider"], "runpod")
        self.assertEqual(status["hook"], "runpod_hook")
        self.assertTrue(status["default_off"])
        self.assertTrue(status["mock_transport_only"])
        self.assertTrue(status["wiring"]["transport_wired"])
        self.assertFalse(status["wiring"]["transport_live"])
        self.assertTrue(status["wiring"]["credential_resolver_wired"])
        self.assertEqual(status["outstanding_requests"], [])
        self.assertEqual(status["attempts_recorded"], 1)
        self.assertFalse(status["provider_cancel_confirmed_ever"])
        gates = " ".join(status["live_gates_pending"])
        # The pending live gates are reported verbatim, including D1 and the
        # CEO spend approval.
        self.assertIn("D1", gates)
        self.assertIn("wp-1j5.9", gates)
        # Observability never carries the token — status and ledger are JSON-safe.
        blob = json.dumps(status) + json.dumps(hook.attempts())
        self.assertNotIn(_FAKE_TOKEN, blob)
        attempt = hook.attempts()[-1]
        self.assertEqual(
            set(attempt),
            {
                "request_id",
                "project_id",
                "state",
                "registered_at",
                "ended_at",
                "lease_passed",
                "cancel_requested",
                "error_code",
                "release_outcome",
                "release_owner",
                "provider_cancel_confirmed",
                "capacity_reusable",
            },
        )

    def test_hook_is_unwired_and_inert_until_a_future_milestone_attaches_it(self):
        # Structural fact for the exact review: nothing in the repo's server or
        # dispatch surface imports this module yet — it is inert wiring. (A
        # source-level check keeps the bead's "execution remains strictly
        # gated" claim honest.)
        server_source = (WOLFEDEN_DIR / "server.py").read_text(encoding="utf-8")
        self.assertNotIn("runpod_hook", server_source)
        self.assertNotIn("RunPodHook", server_source)


# ---------------------------------------------------------------------------
# Owner correction (wp-1j5.10, on 2fc7b67): strict is_live declaration
# ---------------------------------------------------------------------------


class TestStrictIsLiveDeclaration(unittest.TestCase):
    """Only an **exact** boolean ``is_live = False`` declaration passes. A
    missing attribute, ``None``, ``0`` or any other value — truthy or falsy —
    fails closed as live: zero resolver calls, zero transport calls, the
    adapter never constructed, and ``status()`` reports the transport as live
    (treated as such) rather than silently non-live."""

    def test_only_exact_false_declaration_is_accepted(self):
        class _NoneLive(_NoIsLiveTransport):
            is_live = None

        class _ZeroLive(_NoIsLiveTransport):
            is_live = 0

        class _TruthyLive(_NoIsLiveTransport):
            is_live = "yes"

        class _DeclaredNonLive(_NoIsLiveTransport):
            is_live = False

        variants = (
            ("missing", _NoIsLiveTransport()),
            ("None", _NoneLive()),
            ("zero", _ZeroLive()),
            ("truthy", _TruthyLive()),
        )
        for label, transport in variants:
            with self.subTest(label=label):
                resolver = _TrustedResolver()
                hook = _hook(transport=transport, credential_resolver=resolver)
                with self.assertRaises(hook_mod.LiveTransportRefused) as cm:
                    hook.dispatch_chat(
                        messages=_MESSAGES, policy=_policy(), request_id="strict-refused"
                    )
                self.assertEqual(cm.exception.code, "runpod_hook_live_transport_refused")
                # Fail closed with zero calls: the resolver was never consulted
                # and the transport never reached the wire.
                self.assertEqual(resolver.calls, [])
                self.assertEqual(transport.calls, [])
                self.assertEqual(transport.cancelled, [])
                # The adapter was never constructed around a non-declared transport.
                self.assertIsNone(hook._adapter)
                st = hook.status()
                wiring = st["wiring"]
                self.assertTrue(wiring["transport_wired"])
                self.assertTrue(wiring["transport_live"])  # treated as live: fail closed
                self.assertTrue(st["default_off"])
                self.assertTrue(st["mock_transport_only"])
                attempt = hook.attempts()[-1]
                self.assertEqual(attempt["state"], "refused_pre_dispatch")
                self.assertEqual(attempt["error_code"], "runpod_hook_live_transport_refused")
                # A cancel fires nothing at the refused transport.
                result = hook.cancel("strict-refused")
                self.assertFalse(result["cancelled"])
                self.assertEqual(transport.cancelled, [])

        # Positive control: the exact declaration ``is_live = False`` passes and
        # dispatches through the same injected fake.
        ok = _DeclaredNonLive()
        resolver = _TrustedResolver()
        hook = _hook(transport=ok, credential_resolver=resolver)
        response = hook.dispatch_chat(messages=_MESSAGES, policy=_policy(), request_id="strict-ok")
        self.assertEqual(response.status, 200)
        self.assertEqual(len(ok.calls), 1)
        self.assertEqual(resolver.calls, [_FAKE_PROJECT])
        wiring = hook.status()["wiring"]
        self.assertTrue(wiring["transport_wired"])
        self.assertFalse(wiring["transport_live"])


if __name__ == "__main__":
    unittest.main(verbosity=2)