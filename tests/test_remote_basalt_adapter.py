#!/usr/bin/env python3
"""Hermetic tests for the rented-node adapter & per-node slot accounting (wp-1j5.7).

Phase 2 of the $20 RTX 5090 pilot. Every test is hermetic: no live network, no
cloud pod, no money. The adapter is exercised through its injected
:class:`MockTransport`; slot accounting runs against throwaway temp dirs.

Covers, per the wp-1j5.7 brief:
1. L7 route allowlist fails closed (G0-R1) — including the Anthropic surface (D1).
2. Opt-in default-deny and hard blocks (human-only / private commercial / P0 etc.).
3. Sticky ``X-WP-Session-Key`` / ``X-WP-Prefix-Key`` determinism.
4. Pre-egress secret scrubber fails closed and never logs a value (G0-R3).
5. Mock-transport cancellation releases the slot within the G0-R5 2s budget.
6. Per-node 2B/2R caps that never loosen the global 10-agent ceiling.
7. Caller-owned cancellation lease (wp-1j5.10): the adapter borrows ``lease=``,
   releases it exactly once on cancel/completion/error with explicit race
   ownership, and measures the G0-R5 budget from the cancel invocation.
8. Trusted post-scrub credential injection (wp-1j5.10): default-off inert
   adapter, a project-scoped trusted resolver as the only auth source,
   fail-closed live dispatch, caller-auth refusal, a strict extra-header
   allowlist, fingerprint-only metadata, leak-free errors — and the merged
   cancel-lease semantics preserved under injection.
"""

from __future__ import annotations

import io
import os
import pathlib
import sys
import tempfile
import threading
import traceback
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import basalt_slots as bs  # noqa: E402
import fleet_planner as fp  # noqa: E402
import remote_basalt_adapter as rba  # noqa: E402


# A policy that passes the gate: opted in, public, no hard-blocked class.
_OPTED_IN = {"remote_inference_opt_in": True}
_ENABLED_FLEET = {"rented_node_policy": "overflow"}


def _adapter(**kwargs):
    kwargs.setdefault("transport", rba.MockTransport())
    kwargs.setdefault("fleet_policy", dict(_ENABLED_FLEET))
    return rba.RemoteBasaltAdapter(**kwargs)


# ---------------------------------------------------------------------------
# 1. L7 route allowlist (G0-R1, seam S1/D1)
# ---------------------------------------------------------------------------


class TestRouteAllowlist(unittest.TestCase):
    def test_exact_allowlist_contents(self):
        self.assertEqual(
            rba.ALLOWED_ROUTES,
            frozenset({
                ("POST", "/v1/chat/completions"),
                ("GET", "/v1/models"),
                ("GET", "/health"),
            }),
        )

    def test_anthropic_surface_is_refused(self):
        # Delta D1: /v1/messages is NOT in the allowlist, so it must fail closed.
        for method, path in (("POST", "/v1/messages"), ("POST", "/v1/messages/count_tokens")):
            with self.subTest(path=path):
                self.assertFalse(rba.is_route_allowed(method, path))
                with self.assertRaises(rba.RouteNotAllowed) as cm:
                    rba._assert_route_allowed(method, path)
                self.assertEqual(cm.exception.code, "route_not_allowed")

    def test_disallowed_routes_raise(self):
        for method, path in (
            ("DELETE", "/v1/models"),
            ("POST", "/v1/models"),
            ("GET", "/v1/chat/completions"),
            ("GET", "/admin"),
            ("POST", "/v1/embeddings"),
            ("GET", "/v1/models/x"),
            ("POST", "/v1/chat/completions/../admin"),
            ("GET", "/health/secrets"),
            ("PUT", "/health"),
        ):
            with self.subTest(method=method, path=path):
                self.assertFalse(rba.is_route_allowed(method, path))

    def test_allowlist_normalizes_query_and_trailing_slash(self):
        self.assertTrue(rba.is_route_allowed("get", "/v1/models?x=1"))
        self.assertTrue(rba.is_route_allowed("GET", "/health/"))
        self.assertTrue(rba.is_route_allowed("POST", "/v1/chat/completions#frag"))
        self.assertTrue(rba.is_route_allowed("  get  ", " /v1/models "))

    def test_malformed_route_is_refused_not_crashed(self):
        for method, path in ((None, "/v1/models"), ("GET", None), ("GET", "v1/models"), ("", "/health")):
            with self.subTest(method=method, path=path):
                self.assertFalse(rba.is_route_allowed(method, path))

    def test_rejected_route_never_reaches_the_transport(self):
        # The brief's negative set: every refused route must raise RouteNotAllowed
        # AND send nothing. Enforcement is re-asserted inside _dispatch, so even a
        # hand-built ``built`` dict cannot smuggle a route past the allowlist — and
        # since the dispatch re-derives the URL from the allowlisted path
        # (should-fix #1), the smuggled ``url`` host is never used either.
        refused = (
            ("POST", "/v1/embeddings"),
            ("GET", "/admin"),
            ("GET", "/v1/models/x"),
            ("POST", "/v1/chat/completions/../admin"),
            ("GET", "/v1/models/../health"),
            ("PUT", "/v1/models"),
            ("TRACE", "/health"),
            ("POST", "/v1/messages"),
        )
        for method, path in refused:
            with self.subTest(method=method, path=path):
                transport = rba.MockTransport()
                adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
                with self.assertRaises(rba.RouteNotAllowed):
                    adapter._dispatch(  # deliberately bypass the public guard to prove the send path
                        {"method": method, "path": path, "url": "http://x" + path, "headers": {}, "body": b""},
                        request_id="t1",
                    )
                self.assertEqual(transport.calls, [])

    def test_allowed_route_passes_through_the_same_send_path(self):
        # Positive control for the test above: an allowlisted route through the
        # same _dispatch path DOES reach the transport exactly once. The URL the
        # transport sees is re-derived from base_url + the allowlisted path
        # (should-fix #1), not the hand-built ``url`` field.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        adapter._dispatch(
            {"method": "GET", "path": "/health", "url": "http://x/health", "headers": {}, "body": b""},
            request_id="ok-1",
        )
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["method"], "GET")
        self.assertEqual(transport.calls[0]["url"], "http://127.0.0.1:8085/health")

    def test_dispatch_rederives_url_ignoring_off_host_url(self):
        # Should-fix #1 negative: a hand-built dict whose ``url`` points at
        # another host must still be sent to the adapter's validated base_url —
        # only the allowlisted path is trusted.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        adapter._dispatch(
            {
                "method": "POST",
                "path": "/v1/chat/completions",
                "url": "http://evil.example.com/v1/chat/completions",
                "headers": {},
                "body": b"{}",
            },
            request_id="off-1",
        )
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0]["url"], "http://127.0.0.1:8085/v1/chat/completions")
        self.assertNotIn("evil.example.com", str(transport.calls))


# ---------------------------------------------------------------------------
# 2. Opt-in default-deny + hard blocks (seam S6/D3)
# ---------------------------------------------------------------------------


class TestPolicyGate(unittest.TestCase):
    def test_default_deny_without_opt_in(self):
        verdict = rba.evaluate_remote_egress_policy({})
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["code"], "opt_in_required")
        self.assertFalse(verdict["hard_block"])

    def test_hard_block_human_only_even_when_opted_in(self):
        verdict = rba.evaluate_remote_egress_policy({"remote_inference_opt_in": True, "human_only": True})
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["code"], "human_only_project")
        self.assertTrue(verdict["hard_block"])

    def test_hard_block_private_commercial_repo(self):
        verdict = rba.evaluate_remote_egress_policy(
            {"remote_inference_opt_in": True, "private": True, "commercial": True}
        )
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["code"], "private_commercial_repo")
        self.assertTrue(verdict["hard_block"])

    def test_private_but_non_commercial_is_allowed_when_opted_in(self):
        # Only the private *commercial* combination is a hard block.
        verdict = rba.evaluate_remote_egress_policy({"remote_inference_opt_in": True, "private": True})
        self.assertTrue(verdict["allowed"])

    def test_hard_block_numeric_flags_fail_closed(self):
        # M3: int/float values are read like basalt_slots._coerce_bool, so a
        # hard-block flag written as a number (human_only: 1) still blocks —
        # the old bool-only read silently failed open.
        for value in (1, 0.5, 2, -1, 1.0):
            with self.subTest(value=value):
                verdict = rba.evaluate_remote_egress_policy(
                    {"remote_inference_opt_in": True, "human_only": value}
                )
                self.assertFalse(verdict["allowed"])
                self.assertEqual(verdict["code"], "human_only_project")
                self.assertTrue(verdict["hard_block"])

    def test_hard_block_garbage_string_fails_closed(self):
        # M3: an *unreadable* value on a block flag fails closed (blocks), never
        # open (allows).
        for value in ("banana", "maybe", "[ ]", {"x": 1}, ["yes"]):
            with self.subTest(value=value):
                verdict = rba.evaluate_remote_egress_policy(
                    {"remote_inference_opt_in": True, "human_only": value}
                )
                self.assertFalse(verdict["allowed"])
                self.assertEqual(verdict["code"], "human_only_project")
                self.assertTrue(verdict["hard_block"])
        verdict = rba.evaluate_remote_egress_policy(
            {"remote_inference_opt_in": True, "private": "banana", "commercial": True}
        )
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["code"], "private_commercial_repo")

    def test_numeric_opt_in_and_blank_flags(self):
        # M3 cuts both ways: a numeric opt-in (1) DOES opt in, and absent/None/
        # blank flags stay False so a normal project is never blocked by a
        # missing or empty key. A garbled *opt-in* value fails closed the other
        # way: not opted in.
        self.assertTrue(rba.evaluate_remote_egress_policy({"remote_inference_opt_in": 1})["allowed"])
        verdict = rba.evaluate_remote_egress_policy(
            {"remote_inference_opt_in": True, "human_only": None, "private": "", "commercial": "   "}
        )
        self.assertTrue(verdict["allowed"])
        verdict = rba.evaluate_remote_egress_policy({"remote_inference_opt_in": "maybe"})
        self.assertFalse(verdict["allowed"])
        self.assertEqual(verdict["code"], "opt_in_required")

    def test_adapter_refuses_numeric_human_only(self):
        # M3 end-to-end: the int form must block the dispatch, not just the verdict.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        with self.assertRaises(rba.WorkloadBlocked):
            adapter.chat_completions(
                messages=[{"role": "user", "content": "hi"}],
                policy={"remote_inference_opt_in": True, "human_only": 1},
            )
        self.assertEqual(transport.calls, [])

    def test_hard_block_sensitive_workload_classes(self):
        for cls in ("p0", "security", "auth", "billing", "secret", "payment", "migration", "credentials"):
            with self.subTest(cls=cls):
                verdict = rba.evaluate_remote_egress_policy(
                    {"remote_inference_opt_in": True, "workload_class": cls}
                )
                self.assertFalse(verdict["allowed"], cls)
                self.assertTrue(verdict["hard_block"], cls)
                self.assertEqual(verdict["code"], "hard_blocked_workload")

    def test_hard_block_via_tags(self):
        verdict = rba.evaluate_remote_egress_policy(
            {"remote_inference_opt_in": True, "workload_tags": ["security", "docs"]}
        )
        self.assertFalse(verdict["allowed"])
        self.assertTrue(verdict["hard_block"])

    def test_opted_in_public_workload_allowed(self):
        verdict = rba.evaluate_remote_egress_policy({"remote_inference_opt_in": True, "workload_class": "docs"})
        self.assertTrue(verdict["allowed"])

    def test_adapter_refuses_dispatch_without_opt_in(self):
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        with self.assertRaises(rba.OptInRequired):
            adapter.chat_completions(messages=[{"role": "user", "content": "hi"}], policy={})
        self.assertEqual(transport.calls, [])

    def test_adapter_refuses_hard_blocked_project(self):
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        with self.assertRaises(rba.WorkloadBlocked):
            adapter.chat_completions(
                messages=[{"role": "user", "content": "hi"}],
                policy={"remote_inference_opt_in": True, "human_only": True},
            )
        self.assertEqual(transport.calls, [])

    def test_adapter_refuses_when_node_policy_off(self):
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy={"rented_node_policy": "off"})
        with self.assertRaises(rba.RentedNodeUnavailable):
            adapter.chat_completions(messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN))
        self.assertEqual(transport.calls, [])

    def test_adapter_enabled_helper(self):
        self.assertFalse(rba.adapter_enabled(policy=_OPTED_IN, fleet_policy={"rented_node_policy": "off"}))
        self.assertTrue(rba.adapter_enabled(policy=_OPTED_IN, fleet_policy={"rented_node_policy": "overflow"}))
        self.assertFalse(rba.adapter_enabled(policy={}, fleet_policy={"rented_node_policy": "overflow"}))

    def test_unknown_node_policy_fails_closed(self):
        # Should-fix #4: a policy outside the fleet vocabulary (typo, stale
        # value) is NOT read as "something other than off" — it refuses.
        for bad in ("banana", "ON", "1", "true", "off-by-default"):
            with self.subTest(policy=bad):
                self.assertFalse(
                    rba.adapter_enabled(policy=_OPTED_IN, fleet_policy={"rented_node_policy": bad})
                )
        with mock.patch.dict(os.environ, {"WOLFEPACK_RENTED_NODE_POLICY": "banana"}):
            self.assertFalse(rba.adapter_enabled(policy=_OPTED_IN, fleet_policy={}))

    def test_adapter_refuses_garbage_node_policy(self):
        # End-to-end: a garbage fleet policy must refuse the dispatch, not fall
        # through to the opt-in gate and egress.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy={"rented_node_policy": "banana"})
        with self.assertRaises(rba.RentedNodeUnavailable):
            adapter.chat_completions(messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN))
        self.assertEqual(transport.calls, [])


# ---------------------------------------------------------------------------
# 3. Sticky affinity headers (seam S2/D6)
# ---------------------------------------------------------------------------


class TestStickyHeaders(unittest.TestCase):
    def test_headers_are_deterministic(self):
        first = rba.sticky_headers(session_id="sess-42", prefix="pup/branch-x")
        second = rba.sticky_headers(session_id="sess-42", prefix="pup/branch-x")
        self.assertEqual(first, second)
        self.assertIn(rba.HEADER_SESSION_KEY, first)
        self.assertIn(rba.HEADER_PREFIX_KEY, first)

    def test_distinct_inputs_differ(self):
        a = rba.sticky_headers(session_id="sess-a", prefix="p")
        b = rba.sticky_headers(session_id="sess-b", prefix="p")
        self.assertNotEqual(a[rba.HEADER_SESSION_KEY], b[rba.HEADER_SESSION_KEY])
        self.assertEqual(a[rba.HEADER_PREFIX_KEY], b[rba.HEADER_PREFIX_KEY])

    def test_empty_dimensions_are_omitted(self):
        self.assertEqual(rba.sticky_headers(), {})
        only_session = rba.sticky_headers(session_id="s")
        self.assertIn(rba.HEADER_SESSION_KEY, only_session)
        self.assertNotIn(rba.HEADER_PREFIX_KEY, only_session)

    def test_built_request_carries_sticky_headers(self):
        adapter = _adapter()
        built = adapter.build_request(
            messages=[{"role": "user", "content": "hello"}],
            policy=dict(_OPTED_IN),
            session_id="sess-42",
            prefix="prefix-7",
        )
        self.assertIn(rba.HEADER_SESSION_KEY, built["headers"])
        self.assertIn(rba.HEADER_PREFIX_KEY, built["headers"])
        self.assertEqual(built["headers"][rba.HEADER_SESSION_KEY], rba.derive_session_key("sess-42"))

    def test_header_values_are_stable_across_calls(self):
        adapter = _adapter()
        b1 = adapter.build_request(messages=[{"role": "user", "content": "x"}], policy=dict(_OPTED_IN), session_id="s")
        b2 = adapter.build_request(messages=[{"role": "user", "content": "y"}], policy=dict(_OPTED_IN), session_id="s")
        self.assertEqual(b1["headers"][rba.HEADER_SESSION_KEY], b2["headers"][rba.HEADER_SESSION_KEY])


# ---------------------------------------------------------------------------
# 4. Pre-egress secret scrubber (G0-R3, seam S3/D10)
# ---------------------------------------------------------------------------


class TestSecretScrubber(unittest.TestCase):
    def test_scan_detects_each_pattern_kind(self):
        samples = {
            "openai_key": "sk-" + "a" * 24,
            "runpod_key": "rpa_" + "b" * 20,
            "github_token": "ghp_" + "c" * 24,
            "aws_access_key": "AKIA" + "D" * 16,
            "anthropic_key": "sk-ant-" + "e" * 20,
            "bearer_token": "Bearer " + "f" * 24,
            "private_key": "-----BEGIN RSA PRIVATE KEY-----",
        }
        for kind, sample in samples.items():
            with self.subTest(kind=kind):
                result = rba.scan_for_secrets(sample)
                self.assertFalse(result.clean)
                self.assertIn(kind, {f.kind for f in result.findings})

    def test_scan_detects_env_assignment(self):
        result = rba.scan_for_secrets("OPENAI_API_KEY=sk-abc\nSAFE_VAR=ok\n")
        self.assertFalse(result.clean)
        self.assertIn("env_assignment", {f.kind for f in result.findings})

    def test_scan_is_clean_for_benign_text(self):
        result = rba.scan_for_secrets({"messages": [{"role": "user", "content": "explain quicksort"}]})
        self.assertTrue(result.clean)
        self.assertEqual(result.findings, ())

    def test_findings_never_carry_the_secret_value(self):
        secret = "sk-" + "z" * 24
        result = rba.scan_for_secrets({"content": f"key={secret}"})
        blob = repr(result.as_dict())
        self.assertNotIn(secret, blob)
        # Only the kind/count/location survive.
        for finding in result.findings:
            self.assertEqual(set(finding.as_dict()), {"kind", "location", "count"})

    def test_block_mode_raises_and_never_logs_value(self):
        secret = "ghp_" + "q" * 24
        with self.assertRaises(rba.SecretDetected) as cm:
            rba.scrub_text({"content": f"token {secret}"}, mode="block")
        self.assertEqual(cm.exception.code, "remote_secret_detected")
        self.assertNotIn(secret, str(cm.exception))

    def test_redact_mode_masks_the_value(self):
        secret = "rpa_" + "r" * 20
        scrubbed, result = rba.scrub_text({"content": f"key {secret} here"}, mode="redact")
        self.assertFalse(result.clean)
        self.assertNotIn(secret, scrubbed["content"])
        self.assertIn("[REDACTED-SECRET]", scrubbed["content"])

    def test_invalid_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            rba.scrub_text("x", mode="nonsense")

    def test_adapter_blocks_on_secret_in_messages(self):
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        with self.assertRaises(rba.SecretDetected):
            adapter.chat_completions(
                messages=[{"role": "user", "content": "use sk-" + "a" * 30}],
                policy=dict(_OPTED_IN),
            )
        self.assertEqual(transport.calls, [])

    def test_adapter_blocks_on_secret_in_headers(self):
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        with self.assertRaises(rba.SecretDetected):
            adapter.chat_completions(
                messages=[{"role": "user", "content": "hi"}],
                policy=dict(_OPTED_IN),
                extra_headers={"Authorization": "Bearer " + "t" * 30},
            )
        self.assertEqual(transport.calls, [])

    def test_adapter_redact_mode_sends_masked_body(self):
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), scrub_mode="redact"
        )
        secret = "sk-" + "m" * 24
        adapter.chat_completions(
            messages=[{"role": "user", "content": f"key {secret}"}],
            policy=dict(_OPTED_IN),
        )
        self.assertEqual(len(transport.calls), 1)
        self.assertNotIn(secret.encode("utf-8"), transport.calls[0]["body"])

    def test_adapter_redact_mode_scrubs_secret_headers(self):
        # M2 negative: in redact mode the scrubbed *header* copy is what egresses.
        # The old code scanned a throwaway copy and sent the original, so a
        # secret-bearing Authorization header left the machine in full.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), scrub_mode="redact"
        )
        secret = "sk-" + "h" * 24
        adapter.chat_completions(
            messages=[{"role": "user", "content": "hi"}],
            policy=dict(_OPTED_IN),
            extra_headers={"Authorization": "Bearer " + secret},
        )
        self.assertEqual(len(transport.calls), 1)
        sent_headers = transport.calls[0]["headers"]
        self.assertNotIn(secret, str(sent_headers))
        self.assertIn("[REDACTED-SECRET]", sent_headers.get("Authorization", ""))
        # The built dict itself must carry the scrubbed copy, not the original.
        built = adapter.build_request(
            messages=[{"role": "user", "content": "hi"}],
            policy=dict(_OPTED_IN),
            extra_headers={"Authorization": "Bearer " + secret},
        )
        self.assertNotIn(secret, str(built["headers"]))
        self.assertFalse(built["scan"].clean)

    def test_adapter_fails_closed_when_scrubber_cannot_run(self):
        # G0-R3: a scrubber that crashes (or cannot decide) must NOT let bytes
        # out — the request fails closed before the transport is touched.
        for mode in ("block", "redact"):
            with self.subTest(mode=mode):
                transport = rba.MockTransport()
                adapter = rba.RemoteBasaltAdapter(
                    transport=transport, fleet_policy=dict(_ENABLED_FLEET), scrub_mode=mode
                )
                with mock.patch.object(rba, "scrub_text", side_effect=RuntimeError("scrubber exploded")):
                    with self.assertRaises(rba.ScrubberFailed) as cm:
                        adapter.chat_completions(
                            messages=[{"role": "user", "content": "hi"}],
                            policy=dict(_OPTED_IN),
                        )
                self.assertEqual(cm.exception.code, "remote_scrub_failed")
                self.assertEqual(transport.calls, [])

    def test_adapter_rejects_unknown_scrub_mode_at_construction(self):
        # A mode the scrubber cannot honour is refused before any request exists.
        with self.assertRaises(ValueError):
            rba.RemoteBasaltAdapter(transport=rba.MockTransport(), scrub_mode="yolo")


# ---------------------------------------------------------------------------
# 5. Cancellation & slot release (G0-R5, seam S5)
# ---------------------------------------------------------------------------


class TestCancellation(unittest.TestCase):
    def test_cancel_releases_within_budget(self):
        transport = rba.MockTransport(delay_s=1.0)
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        built = adapter.build_request(messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN))
        # Simulate a dispatch that is in flight, then cancel it.
        import threading

        result: dict = {}

        def _run():
            try:
                adapter._dispatch(built, request_id="req-1")
            except rba.RequestCancelled:
                result["cancelled"] = True

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        # Wait until the transport records the send, then cancel.
        for _ in range(100):
            if transport.calls:
                break
            threading.Event().wait(0.005)
        outcome = adapter.cancel_request("req-1")
        thread.join(timeout=5)
        self.assertTrue(outcome["cancelled"])
        self.assertLessEqual(outcome["release_latency_s"], rba.G0_R5_SLOT_RELEASE_BUDGET_S)
        self.assertTrue(outcome["within_budget"])
        self.assertTrue(result.get("cancelled"))

    def test_cancel_unknown_request_is_a_noop(self):
        adapter = _adapter()
        outcome = adapter.cancel_request("does-not-exist")
        self.assertFalse(outcome["cancelled"])
        self.assertIsNone(outcome["release_latency_s"])
        self.assertTrue(outcome["within_budget"])

    def test_release_budget_constant_matches_no_go_trigger(self):
        # G0-R5 GO is <= 2.0s; the NO-GO trigger is a > 5s slot hang.
        self.assertEqual(rba.G0_R5_SLOT_RELEASE_BUDGET_S, 2.0)

    def test_inflight_is_cleared_after_dispatch(self):
        adapter = _adapter()
        adapter.chat_completions(messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN))
        self.assertEqual(adapter.inflight_request_ids(), [])


# ---------------------------------------------------------------------------
# 5c. Caller-owned cancellation lease (wp-1j5.10): the adapter borrows the
#     caller's slot lease via ``lease=``, releases it exactly once on
#     cancel/completion/error with explicit race ownership, and measures the
#     G0-R5 budget from the cancel invocation. Hermetic throughout: fake
#     leases, a fake transport and a fake clock — no sockets, keys, auth,
#     provider catalog, provisioning or spend. The one real-lease test uses a
#     throwaway temp-dir slot pool, never the live one.
# ---------------------------------------------------------------------------


class _CountingLease:
    """Duck-typed stand-in for :class:`basalt_slots.BasaltSlotLease`.

    Counts every ``release()`` call — deliberately **not** internally
    idempotent, so tests can prove the *adapter* never releases a borrowed
    lease twice (a real ``BasaltSlotLease`` would absorb a double release and
    hide the bug). ``on_release`` hooks a fake clock into the release path.
    """

    def __init__(self, *, on_release=None):
        self.releases = 0
        self._lock = threading.Lock()
        self._on_release = on_release

    def release(self) -> bool:
        with self._lock:
            self.releases += 1
        if self._on_release is not None:
            self._on_release()
        return True


class _FakeClock:
    """Controllable monotonic clock for deterministic G0-R5 timing tests."""

    def __init__(self, start: float = 100.0):
        self.value = float(start)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.value

    def advance(self, delta: float) -> None:
        with self._lock:
            self.value += delta


class _RaisingTransport(rba.Transport):
    """Transport whose ``send`` always fails — exercises the error release path."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.cancelled: list[str] = []

    def send(self, *, method, url, headers, body, timeout, request_id):  # type: ignore[no-untyped-def]
        self.calls.append(str(request_id))
        raise RuntimeError("transport exploded")

    def cancel(self, request_id) -> bool:  # type: ignore[no-untyped-def]
        self.cancelled.append(str(request_id))
        return True


def _blocking_responder(gate: threading.Event, timeout: float = 5.0):
    """A ``MockTransport`` responder that blocks until ``gate`` opens."""

    def _responder(**kwargs):  # type: ignore[no-untyped-def]
        gate.wait(timeout)
        return rba.TransportResponse(status=200, body='{"ok": true}')

    return _responder


def _wait_for(predicate, attempts: int = 400) -> bool:
    """Poll ``predicate`` until true (or attempts exhausted). No sleep lib needed."""
    for _ in range(attempts):
        if predicate():
            return True
        threading.Event().wait(0.005)
    return bool(predicate())


class TestCancellationLease(unittest.TestCase):
    """wp-1j5.10: borrowed-lease release ownership + G0-R5 cancel timing."""

    def test_cancel_releases_borrowed_lease_exactly_once(self):
        # Cancel wins the race: it claims the release; the dispatch thread's
        # unwinding finally block must then no-op (no double release).
        gate = threading.Event()
        transport = rba.MockTransport(responder=_blocking_responder(gate))
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        lease = _CountingLease()
        outcome: dict = {}

        def _run():
            try:
                adapter.chat_completions(
                    messages=[{"role": "user", "content": "hi"}],
                    policy=dict(_OPTED_IN),
                    request_id="req-cancel-race",
                    lease=lease,
                )
            except rba.RequestCancelled:
                outcome["cancelled"] = True

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        self.assertTrue(_wait_for(lambda: transport.calls), "dispatch never reached transport")
        result = adapter.cancel_request("req-cancel-race")
        gate.set()
        thread.join(timeout=5)
        self.assertTrue(result["cancelled"])
        self.assertTrue(result["release_claimed"])  # this cancel performed the release
        self.assertTrue(result["within_budget"])
        self.assertEqual(lease.releases, 1)  # exactly once, never twice
        self.assertTrue(outcome.get("cancelled"))
        self.assertEqual(adapter.inflight_request_ids(), [])

    def test_cancel_after_completion_releases_nothing_stale(self):
        # Completion wins the race: the dispatch's finally released the lease;
        # a later cancel finds no in-flight record and must not touch it.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        lease = _CountingLease()
        resp = adapter.chat_completions(
            messages=[{"role": "user", "content": "hi"}],
            policy=dict(_OPTED_IN),
            request_id="req-done",
            lease=lease,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(lease.releases, 1)  # completion released exactly once
        outcome = adapter.cancel_request("req-done")
        self.assertFalse(outcome["cancelled"])
        self.assertIsNone(outcome["release_latency_s"])
        self.assertFalse(outcome["release_claimed"])
        self.assertEqual(outcome.get("reason"), "not_in_flight")
        self.assertEqual(lease.releases, 1)  # the stale cancel released nothing

    def test_release_latency_is_measured_from_cancel_invocation(self):
        # wp-1j5.10 timing fix: a request in flight 50s (fake clock) whose
        # cancel completes in 0.5s is WITHIN budget — the old code measured
        # from started_at and would have flagged a false NO-GO.
        clock = _FakeClock(100.0)
        gate = threading.Event()
        lease = _CountingLease(on_release=lambda: clock.advance(0.5))
        transport = rba.MockTransport(responder=_blocking_responder(gate))
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), now_fn=clock
        )

        def _run():
            try:
                adapter.chat_completions(
                    messages=[{"role": "user", "content": "hi"}],
                    policy=dict(_OPTED_IN),
                    request_id="req-timing",
                    lease=lease,
                )
            except rba.RequestCancelled:
                pass

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        self.assertTrue(_wait_for(lambda: transport.calls))
        clock.advance(50.0)  # in flight far past the 2s budget ...
        result = adapter.cancel_request("req-timing")
        gate.set()
        thread.join(timeout=5)
        self.assertTrue(result["cancelled"])
        # ... but the cancel itself took 0.5s from invocation: GO.
        self.assertEqual(result["release_latency_s"], 0.5)
        self.assertTrue(result["within_budget"])
        self.assertEqual(lease.releases, 1)

    def test_release_slower_than_budget_is_a_no_go_signal(self):
        # The other direction: a cancel whose release work takes > 2s (fake
        # clock) must be flagged NO-GO — the budget governs the cancel path.
        clock = _FakeClock(0.0)
        gate = threading.Event()
        lease = _CountingLease(on_release=lambda: clock.advance(2.5))
        transport = rba.MockTransport(responder=_blocking_responder(gate))
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), now_fn=clock
        )

        def _run():
            try:
                adapter.chat_completions(
                    messages=[{"role": "user", "content": "hi"}],
                    policy=dict(_OPTED_IN),
                    request_id="req-slow",
                    lease=lease,
                )
            except rba.RequestCancelled:
                pass

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        self.assertTrue(_wait_for(lambda: transport.calls))
        result = adapter.cancel_request("req-slow")
        gate.set()
        thread.join(timeout=5)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["release_latency_s"], 2.5)
        self.assertFalse(result["within_budget"])  # NO-GO signal preserved
        self.assertEqual(lease.releases, 1)

    def test_error_path_releases_leased_slot_exactly_once(self):
        # A transport failure must not leak the borrowed lease: the dispatch's
        # error path releases it once; a later stale cancel adds nothing.
        transport = _RaisingTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        lease = _CountingLease()
        with self.assertRaises(RuntimeError):
            adapter.chat_completions(
                messages=[{"role": "user", "content": "hi"}],
                policy=dict(_OPTED_IN),
                request_id="req-err",
                lease=lease,
            )
        self.assertEqual(lease.releases, 1)
        self.assertEqual(adapter.inflight_request_ids(), [])
        outcome = adapter.cancel_request("req-err")
        self.assertFalse(outcome["cancelled"])
        self.assertEqual(lease.releases, 1)

    def test_retry_after_cancel_reborrows_a_fresh_lease(self):
        # Attempt 1 is cancelled mid-flight -> its lease is released exactly
        # once. The retry (fresh request id) borrows a NEW lease, completes,
        # and releases it exactly once. No stale carry-over between attempts.
        gate = threading.Event()
        transport = rba.MockTransport(responder=_blocking_responder(gate))
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        lease1 = _CountingLease()

        def _run():
            try:
                adapter.chat_completions(
                    messages=[{"role": "user", "content": "hi"}],
                    policy=dict(_OPTED_IN),
                    request_id="req-try1",
                    lease=lease1,
                )
            except rba.RequestCancelled:
                pass

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        self.assertTrue(_wait_for(lambda: transport.calls))
        result = adapter.cancel_request("req-try1")
        gate.set()
        thread.join(timeout=5)
        self.assertTrue(result["cancelled"])
        self.assertEqual(lease1.releases, 1)

        # Retry: the gate is open, so this dispatch completes synchronously.
        lease2 = _CountingLease()
        resp = adapter.chat_completions(
            messages=[{"role": "user", "content": "hi"}],
            policy=dict(_OPTED_IN),
            request_id="req-try2",
            lease=lease2,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(lease1.releases, 1)  # the cancelled attempt stays released
        self.assertEqual(lease2.releases, 1)  # the retry released its own borrow once
        self.assertEqual([c["request_id"] for c in transport.calls], ["req-try1", "req-try2"])
        self.assertEqual(adapter.inflight_request_ids(), [])

    def test_a_live_lease_cannot_back_two_concurrent_dispatches(self):
        # Fail closed against double-booking: while the lease is borrowed by an
        # in-flight dispatch, a second dispatch with the SAME lease is refused
        # before touching the transport. After completion the (now stale) lease
        # object may be reused — each borrow still releases exactly once.
        gate = threading.Event()
        transport = rba.MockTransport(responder=_blocking_responder(gate))
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        lease = _CountingLease()

        def _run():
            try:
                adapter.chat_completions(
                    messages=[{"role": "user", "content": "hi"}],
                    policy=dict(_OPTED_IN),
                    request_id="req-first",
                    lease=lease,
                )
            except rba.RequestCancelled:
                pass

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        self.assertTrue(_wait_for(lambda: transport.calls))
        with self.assertRaises(rba.RemoteBasaltError) as cm:
            adapter.chat_completions(
                messages=[{"role": "user", "content": "hi"}],
                policy=dict(_OPTED_IN),
                request_id="req-second",
                lease=lease,
            )
        self.assertEqual(cm.exception.code, "remote_lease_in_use")
        self.assertEqual([c["request_id"] for c in transport.calls], ["req-first"])
        result = adapter.cancel_request("req-first")
        gate.set()
        thread.join(timeout=5)
        self.assertTrue(result["cancelled"])
        self.assertEqual(lease.releases, 1)
        # Stale reuse after completion is allowed; this second borrow releases
        # once more (two borrows, two releases — not a double release).
        resp = adapter.chat_completions(
            messages=[{"role": "user", "content": "hi"}],
            policy=dict(_OPTED_IN),
            request_id="req-third",
            lease=lease,
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(lease.releases, 2)

    def test_reusing_a_live_request_id_is_refused(self):
        # The in-flight dict is keyed by request id: overwriting a live record
        # would orphan its lease (never released) and misdirect cancels at the
        # wrong request. Refuse fail closed while the first dispatch is in
        # flight; after completion the id is free again.
        gate = threading.Event()
        transport = rba.MockTransport(responder=_blocking_responder(gate))
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        lease = _CountingLease()

        def _run():
            try:
                adapter.chat_completions(
                    messages=[{"role": "user", "content": "hi"}],
                    policy=dict(_OPTED_IN),
                    request_id="req-dup",
                    lease=lease,
                )
            except rba.RequestCancelled:
                pass

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        self.assertTrue(_wait_for(lambda: transport.calls))
        with self.assertRaises(rba.RemoteBasaltError) as cm:
            adapter.chat_completions(
                messages=[{"role": "user", "content": "hi"}],
                policy=dict(_OPTED_IN),
                request_id="req-dup",
                lease=_CountingLease(),
            )
        self.assertEqual(cm.exception.code, "remote_request_id_in_use")
        self.assertEqual([c["request_id"] for c in transport.calls], ["req-dup"])
        gate.set()
        thread.join(timeout=5)
        self.assertEqual(lease.releases, 1)
        # The id is free again once the first dispatch finished.
        resp = adapter.chat_completions(
            messages=[{"role": "user", "content": "hi"}],
            policy=dict(_OPTED_IN),
            request_id="req-dup",
        )
        self.assertEqual(resp.status, 200)

    def test_dispatch_without_a_lease_is_unchanged(self):
        # Existing callers (no lease=) keep working exactly as before: probes
        # dispatch, complete and clear in-flight; cancel of an unknown id is a
        # no-op with the documented shape.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        self.assertEqual(
            adapter.chat_completions(
                messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN)
            ).status,
            200,
        )
        self.assertEqual(adapter.get_models(policy=dict(_OPTED_IN)).status, 200)
        self.assertEqual(adapter.health().status, 200)
        self.assertEqual(adapter.inflight_request_ids(), [])
        outcome = adapter.cancel_request("never-existed")
        self.assertFalse(outcome["cancelled"])
        self.assertIsNone(outcome["release_latency_s"])
        self.assertFalse(outcome["release_claimed"])

    def test_real_rented_slot_lease_held_then_released_on_cancel(self):
        # Integration with the real BasaltSlotLease contract (hermetic temp-dir
        # slot pool, no sockets): the borrowed slot lock exists while the
        # request is in flight, is gone after a within-budget cancel, releasing
        # twice is safe, and the slot is immediately reusable.
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp1j510-lease-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(str(tmp), ignore_errors=True))
        runs = tmp / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        caps = {"cap": 4, "builder_cap": 2, "reviewer_cap": 2}
        acquired = bs.acquire_slot_detailed(
            runs, "run-lease-1", "rented-basalt", role="pup",
            pid=1, pid_checker=_fake_pid_checker({1}),
            node_id=bs.NODE_ID_RENTED, **caps,
        )
        self.assertTrue(acquired["acquired"])
        lease = acquired["lease"]
        lock_path = lease.path
        self.assertTrue(lock_path.exists())

        gate = threading.Event()
        transport = rba.MockTransport(responder=_blocking_responder(gate))
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))

        def _run():
            try:
                adapter.chat_completions(
                    messages=[{"role": "user", "content": "hi"}],
                    policy=dict(_OPTED_IN),
                    request_id="req-slot",
                    lease=lease,
                )
            except rba.RequestCancelled:
                pass

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        self.assertTrue(_wait_for(lambda: transport.calls))
        self.assertTrue(lock_path.exists())  # the slot is held while in flight
        result = adapter.cancel_request("req-slot")
        gate.set()
        thread.join(timeout=5)
        self.assertTrue(result["cancelled"])
        self.assertTrue(result["within_budget"])
        self.assertFalse(lock_path.exists())  # released by the cancel, within budget
        self.assertTrue(lease.release())  # idempotent: releasing again is safe
        # The slot is free again: a fresh acquire on the rented node succeeds.
        again = bs.acquire_slot_detailed(
            runs, "run-lease-2", "rented-basalt", role="pup",
            pid=2, pid_checker=_fake_pid_checker({2}),
            node_id=bs.NODE_ID_RENTED, **caps,
        )
        self.assertTrue(again["acquired"])
        again["lease"].release()


# ---------------------------------------------------------------------------
# 5d. Trusted post-scrub credential injection (wp-1j5.10): auth is injected at
#     the final dispatch gate — after the route re-assertion, the scrub and the
#     policy checks — only from an injected, project-scoped trusted resolver;
#     live dispatch fails closed without one; caller-supplied auth headers are
#     refused; extra headers must fit a strict allowlist; only fingerprints are
#     ever recorded. Security pre-review 023941: no wire value may carry CR/LF
#     or control characters — allowlisted extra-header values, resolver tokens
#     and every outbound header at the final gate are checked for the
#     header-injection invariant. Hermetic throughout: synthetic fake tokens,
#     scripted resolver, fake opener — no real credentials, no sockets, no spend.
# ---------------------------------------------------------------------------

_FAKE_PROJECT = "proj-hermetic-1"
_OTHER_FAKE_PROJECT = "proj-someone-else"
# Synthetic stand-in for a credential — shaped like nothing real, long enough
# that the scrubber's bearer-token pattern *would* match it, so a pre-scrub
# injection regression fails these tests loudly.
_FAKE_TOKEN = "fake-test-token-not-a-real-secret-0000"
_OPTED_IN_PROJECT = {"remote_inference_opt_in": True, "project_id": _FAKE_PROJECT}


class _ScriptedResolver(rba.TrustedCredentialResolver):
    """Trusted-resolver stand-in: returns a synthetic credential per ``outcome``.

    Records every ``resolve()`` call so tests can prove the resolver ran — and
    only when it should. The ``raise`` outcome deliberately embeds the fake
    token in the exception message: a leak tripwire for the adapter's
    "never chain, log or re-raise the resolver's error" contract.
    """

    def __init__(self, *, outcome: str = "ok"):
        self.calls: list[str] = []
        self._outcome = outcome

    def resolve(self, project_id):  # type: ignore[no-untyped-def]
        self.calls.append(str(project_id))
        outcome = self._outcome
        if outcome == "raise":
            raise RuntimeError(f"resolver exploded fetching {_FAKE_TOKEN}")
        if outcome == "none":
            return None
        if outcome == "other-project":
            return rba.TrustedCredential(project_id=_OTHER_FAKE_PROJECT, token=_FAKE_TOKEN)
        if outcome == "unscoped":
            return rba.TrustedCredential(project_id="", token=_FAKE_TOKEN)
        if outcome == "empty-token":
            return rba.TrustedCredential(project_id=project_id, token="   ")
        if outcome == "illegal-token":
            # CR/LF + control chars embedded: this token would split headers at
            # the transport. _FAKE_TOKEN inside it is a leak tripwire — no error
            # text, cause chain or traceback may ever carry it.
            return rba.TrustedCredential(
                project_id=project_id,
                token=f"fake\x00token\r\nX-Injected: {_FAKE_TOKEN}",
            )
        if outcome == "bad-type":
            return 12345
        if outcome == "mapping":
            # Tolerant read (house style), padded with whitespace on purpose.
            return {"project_id": project_id, "token": f"  {_FAKE_TOKEN}  "}
        return rba.TrustedCredential(project_id=project_id, token=_FAKE_TOKEN)


class TestTrustedCredentialInjection(unittest.TestCase):
    """wp-1j5.10: default-off inert adapter + trusted post-scrub injection."""

    def test_default_adapter_is_inert_and_injects_nothing(self):
        # Default-off: no resolver, hermetic transport -> the adapter behaves
        # exactly as before wp-1j5.10: dispatch works, no auth header rides.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        resp = adapter.chat_completions(
            messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN_PROJECT)
        )
        self.assertEqual(resp.status, 200)
        sent = transport.calls[0]["headers"]
        self.assertNotIn("Authorization", sent)
        self.assertFalse({k.lower() for k in sent} & rba.AUTH_HEADER_DENY)
        self.assertEqual(adapter.get_models(policy=dict(_OPTED_IN_PROJECT)).status, 200)
        self.assertEqual(adapter.health(policy=dict(_OPTED_IN_PROJECT)).status, 200)
        self.assertEqual(len(transport.calls), 3)

    def test_resolver_injects_scoped_credential_at_final_dispatch(self):
        transport = rba.MockTransport()
        resolver = _ScriptedResolver()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), credential_resolver=resolver
        )
        resp = adapter.chat_completions(
            messages=[{"role": "user", "content": "hi"}],
            policy=dict(_OPTED_IN_PROJECT),
            session_id="sess-1",
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(resolver.calls, [_FAKE_PROJECT])
        sent = transport.calls[0]["headers"]
        self.assertEqual(sent["Authorization"], f"Bearer {_FAKE_TOKEN}")
        # The safe required headers are preserved alongside the credential.
        self.assertEqual(sent["Content-Type"], "application/json")
        self.assertEqual(sent["Accept"], "application/json")
        self.assertEqual(sent[rba.HEADER_SESSION_KEY], rba.derive_session_key("sess-1"))
        # The token never enters the payload/body.
        self.assertNotIn(_FAKE_TOKEN.encode("utf-8"), transport.calls[0]["body"])

    def test_build_request_never_carries_the_credential(self):
        # Injection is a dispatch-time step (after scrub + policy): the bytes
        # build_request returns carry no auth header even while trusted auth
        # is active, and the resolver is not consulted by building.
        resolver = _ScriptedResolver()
        adapter = rba.RemoteBasaltAdapter(
            transport=rba.MockTransport(), fleet_policy=dict(_ENABLED_FLEET),
            credential_resolver=resolver,
        )
        built = adapter.build_request(
            messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN_PROJECT)
        )
        self.assertNotIn("Authorization", built["headers"])
        self.assertEqual(resolver.calls, [])

    def test_each_project_gets_its_own_scoped_credential(self):
        # Per-project authorisation: the resolver is consulted once per dispatch
        # with that dispatch's project id, and no credential crosses projects.
        transport = rba.MockTransport()
        seen: list[tuple[str, str]] = []

        def _resolver(project_id):  # type: ignore[no-untyped-def]
            token = f"fake-{project_id}-token-0000"
            seen.append((project_id, token))
            return rba.TrustedCredential(project_id=project_id, token=token)

        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), credential_resolver=_resolver
        )
        for project in ("proj-a-hermetic", "proj-b-hermetic"):
            adapter.chat_completions(
                messages=[{"role": "user", "content": "hi"}],
                policy={"remote_inference_opt_in": True, "project_id": project},
            )
        self.assertEqual([p for p, _ in seen], ["proj-a-hermetic", "proj-b-hermetic"])
        for i, (call, (project, token)) in enumerate(zip(transport.calls, seen)):
            self.assertEqual(call["headers"]["Authorization"], f"Bearer {token}")
            # No credential crosses projects: the *other* project's token appears
            # in no header of this dispatch.
            other = seen[1 - i][1]
            for value in call["headers"].values():
                self.assertNotIn(other, value)

    def test_mapping_credential_and_plain_callable_resolver_are_accepted(self):
        # Tolerant reads (house style): a mapping credential works — with the
        # padded token normalised — and a bare callable works wherever a
        # resolver instance is expected.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET),
            credential_resolver=_ScriptedResolver(outcome="mapping"),
        )
        adapter.chat_completions(messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN_PROJECT))
        self.assertEqual(transport.calls[0]["headers"]["Authorization"], f"Bearer {_FAKE_TOKEN}")

        transport2 = rba.MockTransport()
        adapter2 = rba.RemoteBasaltAdapter(
            transport=transport2, fleet_policy=dict(_ENABLED_FLEET),
            credential_resolver=lambda pid: rba.TrustedCredential(project_id=pid, token=_FAKE_TOKEN),
        )
        adapter2.chat_completions(messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN_PROJECT))
        self.assertEqual(transport2.calls[0]["headers"]["Authorization"], f"Bearer {_FAKE_TOKEN}")

    def test_missing_project_scope_fails_closed(self):
        # Trusted auth is project-scoped: a dispatch with no project id never
        # consults the resolver and never reaches the transport.
        transport = rba.MockTransport()
        resolver = _ScriptedResolver()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), credential_resolver=resolver
        )
        with self.assertRaises(rba.CredentialRequired) as cm:
            adapter.chat_completions(messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN))
        self.assertEqual(cm.exception.code, "remote_credential_required")
        with self.assertRaises(rba.CredentialRequired):
            adapter.get_models(policy=dict(_OPTED_IN))
        self.assertEqual(resolver.calls, [])
        self.assertEqual(transport.calls, [])

    def test_live_transport_without_resolver_fails_closed_before_any_socket(self):
        # A live (urllib) transport can never egress unauthenticated: no
        # resolver -> CredentialRequired on every probe. The tripwires prove
        # the opener was never built and no socket constructed.
        for call in ("chat", "models", "health"):
            with self.subTest(call=call):
                adapter = rba.RemoteBasaltAdapter(
                    transport=rba.UrllibTransport(), fleet_policy=dict(_ENABLED_FLEET)
                )
                self.assertTrue(adapter.transport.is_live)
                opener_boom = AssertionError("a live dispatch reached the opener without a credential")
                with mock.patch.object(urllib.request, "build_opener", side_effect=opener_boom), \
                        mock.patch("socket.socket", side_effect=AssertionError("a socket was opened")):
                    with self.assertRaises(rba.CredentialRequired) as cm:
                        if call == "chat":
                            adapter.chat_completions(
                                messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN_PROJECT)
                            )
                        elif call == "models":
                            adapter.get_models(policy=dict(_OPTED_IN_PROJECT))
                        else:
                            adapter.health(policy=dict(_OPTED_IN_PROJECT))
                self.assertEqual(cm.exception.code, "remote_credential_required")

    def test_live_transport_dispatch_carries_the_injected_credential(self):
        # The live path end to end, hermetically: UrllibTransport (is_live) +
        # trusted resolver inject the credential and the fake opener sees it.
        # No socket: build_opener is faked, exactly as the redirect/cap tests do.
        recorded: list = []

        class _Opener:
            def open(self, req, timeout=None):  # type: ignore[no-untyped-def]
                recorded.append(req)
                return _FakeResponse(b'{"ok": true}')

        adapter = rba.RemoteBasaltAdapter(
            transport=rba.UrllibTransport(),
            fleet_policy=dict(_ENABLED_FLEET),
            credential_resolver=_ScriptedResolver(),
        )
        with mock.patch.object(urllib.request, "build_opener", return_value=_Opener()):
            resp = adapter.health(policy={"project_id": _FAKE_PROJECT})
        self.assertEqual(resp.status, 200)
        self.assertEqual(len(recorded), 1)
        sent = {str(k).lower(): v for k, v in recorded[0].headers.items()}
        self.assertEqual(sent.get("authorization"), f"Bearer {_FAKE_TOKEN}")

    def test_resolver_failure_paths_fail_closed_without_leaking(self):
        # Every resolver failure fails closed, touches no transport, never
        # borrows (or releases) the caller's lease — and the fake token appears
        # in no exception text, no chained cause and no formatted traceback,
        # even when the resolver's own error message carried it.
        cases = (
            ("none", rba.CredentialUnavailable, "remote_credential_unavailable"),
            ("raise", rba.CredentialUnavailable, "remote_credential_unavailable"),
            ("other-project", rba.CredentialMismatch, "remote_credential_mismatch"),
            ("unscoped", rba.CredentialMismatch, "remote_credential_mismatch"),
            ("empty-token", rba.CredentialUnavailable, "remote_credential_unavailable"),
            ("bad-type", rba.CredentialUnavailable, "remote_credential_unavailable"),
        )
        for outcome, exc_type, code in cases:
            with self.subTest(outcome=outcome):
                transport = rba.MockTransport()
                resolver = _ScriptedResolver(outcome=outcome)
                adapter = rba.RemoteBasaltAdapter(
                    transport=transport, fleet_policy=dict(_ENABLED_FLEET), credential_resolver=resolver
                )
                lease = _CountingLease()
                with self.assertRaises(exc_type) as cm:
                    adapter.chat_completions(
                        messages=[{"role": "user", "content": "hi"}],
                        policy=dict(_OPTED_IN_PROJECT),
                        lease=lease,
                    )
                self.assertEqual(cm.exception.code, code)
                self.assertEqual(transport.calls, [])
                # The credential gate runs before the in-flight record exists:
                # the caller's lease was never borrowed, so it is untouched.
                self.assertEqual(lease.releases, 0)
                self.assertEqual(adapter.inflight_request_ids(), [])
                blob = str(cm.exception) + "".join(
                    traceback.format_exception(type(cm.exception), cm.exception, cm.exception.__traceback__)
                )
                self.assertNotIn(_FAKE_TOKEN, blob)
                self.assertIsNone(cm.exception.__cause__)

    def test_caller_supplied_auth_headers_are_refused(self):
        # No caller-supplied Authorization override: while trusted auth is
        # active the auth-shaped names are refused at build_request, any case.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), credential_resolver=_ScriptedResolver()
        )
        names = (
            "Authorization", "authorization", "AUTHORIZATION",
            "Proxy-Authorization", "Cookie", "X-Api-Key", "X-Auth-Token",
        )
        for name in names:
            with self.subTest(header=name):
                with self.assertRaises(rba.HeaderNotAllowed) as cm:
                    adapter.chat_completions(
                        messages=[{"role": "user", "content": "hi"}],
                        policy=dict(_OPTED_IN_PROJECT),
                        extra_headers={name: f"Bearer {_FAKE_TOKEN}"},
                    )
                self.assertEqual(cm.exception.code, "remote_header_not_allowed")
                # The refusal carries the header *name*, never its value.
                self.assertNotIn(_FAKE_TOKEN, str(cm.exception))
        self.assertEqual(transport.calls, [])

    def test_hand_built_auth_header_is_refused_at_dispatch_too(self):
        # Defence in depth: even a hand-built ``built`` dict (bypassing
        # build_request) cannot smuggle an auth header past the final gate.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), credential_resolver=_ScriptedResolver()
        )
        with self.assertRaises(rba.HeaderNotAllowed):
            adapter._dispatch(
                {"method": "GET", "path": "/health", "url": "http://x/health",
                 "headers": {"Authorization": f"Bearer {_FAKE_TOKEN}"}, "body": b""},
                request_id="hand-auth",
                project_id=_FAKE_PROJECT,
            )
        self.assertEqual(transport.calls, [])

    def test_inert_mode_still_tolerates_legacy_extra_headers(self):
        # Mode-dependence pinned: with no resolver and a hermetic transport the
        # adapter stays inert — legacy extra_headers behave exactly as before
        # wp-1j5.10 (the scrubber still guards them, per section 4).
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(transport=transport, fleet_policy=dict(_ENABLED_FLEET))
        adapter.chat_completions(
            messages=[{"role": "user", "content": "hi"}],
            policy=dict(_OPTED_IN),
            extra_headers={"X-Custom-Trace": "abc123"},
        )
        self.assertEqual(transport.calls[0]["headers"]["X-Custom-Trace"], "abc123")

    def test_strict_extra_header_allowlist_in_trusted_mode(self):
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), credential_resolver=_ScriptedResolver()
        )
        # Allowlisted names pass, under the canonical spelling even when the
        # caller used another casing ...
        adapter.chat_completions(
            messages=[{"role": "user", "content": "hi"}],
            policy=dict(_OPTED_IN_PROJECT),
            extra_headers={"openai-organization": "org-1"},
        )
        sent = transport.calls[0]["headers"]
        self.assertEqual(sent["OpenAI-Organization"], "org-1")
        # ... and the injected credential rides alongside the required headers.
        self.assertEqual(sent["Authorization"], f"Bearer {_FAKE_TOKEN}")
        self.assertEqual(sent["Content-Type"], "application/json")
        # Everything outside the allowlist fails closed — including the
        # adapter-owned affinity keys and the required headers themselves,
        # which are derived, never caller-set.
        for name in ("X-Custom-Trace", "X-WP-Session-Key", "X-WP-Prefix-Key", "Content-Type", "Accept", "User-Agent"):
            with self.subTest(header=name):
                transport2 = rba.MockTransport()
                adapter2 = rba.RemoteBasaltAdapter(
                    transport=transport2, fleet_policy=dict(_ENABLED_FLEET),
                    credential_resolver=_ScriptedResolver(),
                )
                with self.assertRaises(rba.HeaderNotAllowed):
                    adapter2.chat_completions(
                        messages=[{"role": "user", "content": "hi"}],
                        policy=dict(_OPTED_IN_PROJECT),
                        extra_headers={name: "whatever"},
                    )
                self.assertEqual(transport2.calls, [])

    def test_scrubber_block_still_wins_over_injection(self):
        # The scrub runs before injection: a secret in the payload blocks the
        # dispatch and the resolver is never even consulted.
        transport = rba.MockTransport()
        resolver = _ScriptedResolver()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), credential_resolver=resolver
        )
        with self.assertRaises(rba.SecretDetected):
            adapter.chat_completions(
                messages=[{"role": "user", "content": "use sk-" + "a" * 30}],
                policy=dict(_OPTED_IN_PROJECT),
            )
        self.assertEqual(resolver.calls, [])
        self.assertEqual(transport.calls, [])

    def test_scrubber_redact_mode_unchanged_and_credential_still_injected(self):
        # Redact mode keeps masking the caller's secret — and the trusted
        # credential is injected post-scrub, so it is NOT masked by the
        # scrubber's own bearer-token pattern.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET),
            scrub_mode="redact", credential_resolver=_ScriptedResolver(),
        )
        secret = "sk-" + "m" * 24
        adapter.chat_completions(
            messages=[{"role": "user", "content": f"key {secret}"}],
            policy=dict(_OPTED_IN_PROJECT),
        )
        self.assertEqual(len(transport.calls), 1)
        sent = transport.calls[0]
        self.assertNotIn(secret.encode("utf-8"), sent["body"])
        self.assertIn("[REDACTED-SECRET]", sent["body"].decode("utf-8"))
        self.assertEqual(sent["headers"]["Authorization"], f"Bearer {_FAKE_TOKEN}")

    def test_fingerprint_metadata_is_hash_only(self):
        # The only credential-derived metadata is a sha256 fingerprint:
        # deterministic, prefixed, never containing the token. The dispatch
        # stamps it on its in-flight record; nothing raw rides the wire.
        fp = rba.credential_fingerprint(_FAKE_TOKEN)
        self.assertTrue(fp.startswith("sha256:"))
        self.assertEqual(fp, rba.credential_fingerprint(_FAKE_TOKEN))
        self.assertNotIn(_FAKE_TOKEN, fp)

        holder: dict = {}
        seen: list = []

        def _responder(**kwargs):  # type: ignore[no-untyped-def]
            # The in-flight record exists while the send runs; read the stamped
            # fingerprint (internal inspection — hermetic, no live state).
            record = next(iter(holder["adapter"]._inflight.values()), None)
            seen.append(record.credential_fingerprint if record else None)
            return rba.TransportResponse(status=200, body='{"ok": true}')

        transport = rba.MockTransport(responder=_responder)
        holder["adapter"] = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), credential_resolver=_ScriptedResolver()
        )
        holder["adapter"].chat_completions(
            messages=[{"role": "user", "content": "hi"}], policy=dict(_OPTED_IN_PROJECT)
        )
        self.assertEqual(seen, [fp])
        self.assertNotIn(_FAKE_TOKEN.encode("utf-8"), transport.calls[0]["body"])
        self.assertNotIn(fp.encode("utf-8"), transport.calls[0]["body"])

    def test_cancel_with_injected_credential_releases_lease_once(self):
        # The merged cancel-lease semantics survive injection: a dispatch that
        # carries the resolver credential still borrows the caller's lease and
        # releases it exactly once on cancel, within the G0-R5 budget.
        gate = threading.Event()
        transport = rba.MockTransport(responder=_blocking_responder(gate))
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET), credential_resolver=_ScriptedResolver()
        )
        lease = _CountingLease()
        outcome: dict = {}

        def _run():
            try:
                adapter.chat_completions(
                    messages=[{"role": "user", "content": "hi"}],
                    policy=dict(_OPTED_IN_PROJECT),
                    request_id="req-cred-cancel",
                    lease=lease,
                )
            except rba.RequestCancelled:
                outcome["cancelled"] = True

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        self.assertTrue(_wait_for(lambda: transport.calls), "dispatch never reached transport")
        # The credential was injected on the wire before the cancel landed.
        self.assertEqual(transport.calls[0]["headers"]["Authorization"], f"Bearer {_FAKE_TOKEN}")
        result = adapter.cancel_request("req-cred-cancel")
        gate.set()
        thread.join(timeout=5)
        self.assertTrue(result["cancelled"])
        self.assertTrue(result["release_claimed"])
        self.assertTrue(result["within_budget"])
        self.assertEqual(lease.releases, 1)  # exactly once, never twice
        self.assertTrue(outcome.get("cancelled"))
        self.assertEqual(adapter.inflight_request_ids(), [])

    def test_construction_rejects_a_broken_resolver(self):
        # Fail fast: a resolver that is neither an instance with resolve(), nor
        # an object exposing one, nor a callable, is refused at construction.
        for bad in (42, "resolver", {"resolve": "not-callable"}, object()):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    rba.RemoteBasaltAdapter(transport=rba.MockTransport(), credential_resolver=bad)
        # The base interface itself raises NotImplementedError when not overridden.
        with self.assertRaises(NotImplementedError):
            rba.TrustedCredentialResolver().resolve("proj-x")

    # -- security pre-review 023941: CRLF / control-char invariant on values --

    def test_invalid_extra_header_values_rejected_before_transport(self):
        # An allowlisted header *name* must not carry a value that could split
        # headers or smuggle a second request (CRLF injection). Refused before
        # any transport send and before the lease is borrowed; the refusal
        # names the header, never echoes the value or any of its characters.
        illegal = (
            "org\r\nX-Injected: 1",
            "org\ninjected",
            "org\rreturn",
            "org\x00nul",
            "org\x1b[0m",
            "org\x7fdel",
        )
        for name in ("OpenAI-Organization", "OpenAI-Project"):
            for bad in illegal:
                with self.subTest(header=name, value=repr(bad)):
                    transport = rba.MockTransport()
                    resolver = _ScriptedResolver()
                    adapter = rba.RemoteBasaltAdapter(
                        transport=transport, fleet_policy=dict(_ENABLED_FLEET),
                        credential_resolver=resolver,
                    )
                    lease = _CountingLease()
                    with self.assertRaises(rba.HeaderNotAllowed) as cm:
                        adapter.chat_completions(
                            messages=[{"role": "user", "content": "hi"}],
                            policy=dict(_OPTED_IN_PROJECT),
                            lease=lease,
                            extra_headers={name: bad},
                        )
                    self.assertEqual(cm.exception.code, "remote_header_not_allowed")
                    text = str(cm.exception)
                    self.assertIn(name, text)
                    self.assertNotIn(bad, text)
                    self.assertFalse(
                        any(ch in text for ch in bad if not ch.isprintable()),
                        "a control character from the refused value leaked into the error",
                    )
                    # Nothing was sent, the resolver was never consulted and
                    # the caller's lease was never borrowed.
                    self.assertEqual(transport.calls, [])
                    self.assertEqual(resolver.calls, [])
                    self.assertEqual(lease.releases, 0)
                    self.assertEqual(adapter.inflight_request_ids(), [])

    def test_hand_built_dispatch_rejects_invalid_header_values(self):
        # Defence in depth at the final gate: a hand-built ``built`` dict
        # cannot smuggle a CRLF-bearing value past the last check before the
        # transport, even for headers the build-time allowlist never sees.
        transport = rba.MockTransport()
        resolver = _ScriptedResolver()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET),
            credential_resolver=resolver,
        )
        with self.assertRaises(rba.HeaderNotAllowed) as cm:
            adapter._dispatch(
                {"method": "GET", "path": "/health", "url": "http://x/health",
                 "headers": {"Accept": "application/json\r\nX-Injected: 1"}, "body": b""},
                request_id="hand-crlf",
                project_id=_FAKE_PROJECT,
            )
        self.assertEqual(cm.exception.code, "remote_header_not_allowed")
        text = str(cm.exception)
        self.assertIn("Accept", text)
        self.assertNotIn("X-Injected", text)
        self.assertEqual(transport.calls, [])
        self.assertEqual(resolver.calls, [])
        self.assertEqual(adapter.inflight_request_ids(), [])

    def test_valid_allowed_values_still_delivered(self):
        # The complement of 023941: legal values — inner spaces and obs-text
        # included — still ride the wire under their canonical names, next to
        # the injected credential. No safe allowed value is over-blocked.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET),
            credential_resolver=_ScriptedResolver(),
        )
        adapter.chat_completions(
            messages=[{"role": "user", "content": "hi"}],
            policy=dict(_OPTED_IN_PROJECT),
            extra_headers={"openai-organization": "org one", "OpenAI-Project": "proj-42 ✓"},
        )
        self.assertEqual(len(transport.calls), 1)
        sent = transport.calls[0]["headers"]
        self.assertEqual(sent["OpenAI-Organization"], "org one")
        self.assertEqual(sent["OpenAI-Project"], "proj-42 ✓")
        self.assertEqual(sent["Authorization"], f"Bearer {_FAKE_TOKEN}")

    def test_resolver_token_with_illegal_chars_fails_closed(self):
        # The same header-injection invariant on the resolver path: a token
        # carrying CR/LF or control characters is refused before injection —
        # fail closed, nothing sent, lease untouched, and no fragment of the
        # token in the exception text, its cause chain or a formatted traceback.
        transport = rba.MockTransport()
        adapter = rba.RemoteBasaltAdapter(
            transport=transport, fleet_policy=dict(_ENABLED_FLEET),
            credential_resolver=_ScriptedResolver(outcome="illegal-token"),
        )
        lease = _CountingLease()
        with self.assertRaises(rba.CredentialUnavailable) as cm:
            adapter.chat_completions(
                messages=[{"role": "user", "content": "hi"}],
                policy=dict(_OPTED_IN_PROJECT),
                lease=lease,
            )
        self.assertEqual(cm.exception.code, "remote_credential_unavailable")
        self.assertEqual(transport.calls, [])
        self.assertEqual(lease.releases, 0)
        self.assertEqual(adapter.inflight_request_ids(), [])
        blob = str(cm.exception) + "".join(
            traceback.format_exception(type(cm.exception), cm.exception, cm.exception.__traceback__)
        )
        self.assertNotIn(_FAKE_TOKEN, blob)
        self.assertNotIn("X-Injected", blob)
        self.assertIsNone(cm.exception.__cause__)


# ---------------------------------------------------------------------------
# 6. Per-node slot accounting (2B/2R per node, global ceiling 10)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 5b. Transport guards: redirect refusal (M4), response size cap (should-fix
#     #2) and base_url validation (should-fix #3). All hermetic — the opener is
#     a fake, so no socket is ever opened.
# ---------------------------------------------------------------------------


class _FakeOpener:
    """Stands in for urllib's opener: records opens, replays a canned outcome."""

    def __init__(self, outcome):
        self.calls: list[str] = []
        self._outcome = outcome

    def open(self, req, timeout=None):
        self.calls.append(req.full_url)
        if isinstance(self._outcome, Exception):
            raise self._outcome
        return self._outcome


class _FakeResponse:
    def __init__(self, body: bytes, status: int = 200, headers=None):
        self._body = body
        self.status = status
        self.headers = headers if headers is not None else {}

    def read(self, size=-1):
        if size is None or size < 0:
            return self._body
        return self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestTransportRedirectRefusal(unittest.TestCase):
    def test_redirect_refused_handler_raises_http_error(self):
        # M4: the refusing handler turns every 3xx into an HTTPError instead of
        # building a follow-up request (which would carry headers + body off-base).
        handler = rba._RedirectRefusedHandler()
        req = urllib.request.Request("http://127.0.0.1:8085/health")
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    handler.redirect_request(req, None, code, "redirect", {}, "http://evil.example.com/x")
                self.assertEqual(cm.exception.code, code)

    def test_build_opener_installs_the_refusing_handler(self):
        # build_opener skips the default HTTPRedirectHandler when a subclass is
        # passed — exactly one redirect policy is installed, and it refuses.
        opener = urllib.request.build_opener(rba._RedirectRefusedHandler)
        handlers = list(opener.handlers)
        self.assertTrue(any(isinstance(h, rba._RedirectRefusedHandler) for h in handlers))
        self.assertFalse(any(type(h) is urllib.request.HTTPRedirectHandler for h in handlers))

    def test_send_refuses_redirect_with_a_single_transport_call(self):
        # M4 end-to-end (hermetic): a 3xx surfaces as a transport error and the
        # request is NOT replayed against the redirect target.
        transport = rba.UrllibTransport()
        boom = urllib.error.HTTPError(
            "http://127.0.0.1:8085/health",
            302,
            "redirect refused by remote_basalt_adapter (code 302)",
            {},
            io.BytesIO(b""),
        )
        fake = _FakeOpener(boom)
        with mock.patch.object(urllib.request, "build_opener", return_value=fake):
            resp = transport.send(
                method="GET",
                url="http://127.0.0.1:8085/health",
                headers={},
                body=b"",
                timeout=5.0,
                request_id="r-redirect",
            )
        self.assertEqual(fake.calls, ["http://127.0.0.1:8085/health"])
        self.assertEqual(resp.status, 302)
        self.assertIn("redirect refused", resp.error)


class TestTransportResponseCap(unittest.TestCase):
    def test_send_passes_a_normal_response_through(self):
        transport = rba.UrllibTransport()
        fake = _FakeOpener(_FakeResponse(b'{"ok": true}'))
        with mock.patch.object(urllib.request, "build_opener", return_value=fake):
            resp = transport.send(
                method="GET", url="http://127.0.0.1:8085/health",
                headers={}, body=b"", timeout=5.0, request_id="r-ok",
            )
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.error, "")
        self.assertEqual(resp.json(), {"ok": True})

    def test_send_caps_oversized_response_body(self):
        # Should-fix #2: a runaway body fails closed at the cap instead of being
        # buffered whole.
        transport = rba.UrllibTransport()
        fake = _FakeOpener(_FakeResponse(b"a" * 200))
        with mock.patch.object(urllib.request, "build_opener", return_value=fake), \
                mock.patch.object(rba, "MAX_RESPONSE_BYTES", 64):
            resp = transport.send(
                method="GET", url="http://127.0.0.1:8085/v1/models",
                headers={}, body=b"", timeout=5.0, request_id="r-big",
            )
        self.assertEqual(resp.status, 200)
        self.assertIn("cap", resp.error)
        self.assertEqual(resp.body, "")
        self.assertEqual(len(fake.calls), 1)

    def test_send_truncates_oversized_error_body(self):
        transport = rba.UrllibTransport()
        boom = urllib.error.HTTPError(
            "http://127.0.0.1:8085/health", 500, "boom", {}, io.BytesIO(b"e" * 200)
        )
        fake = _FakeOpener(boom)
        with mock.patch.object(urllib.request, "build_opener", return_value=fake), \
                mock.patch.object(rba, "MAX_RESPONSE_BYTES", 64):
            resp = transport.send(
                method="GET", url="http://127.0.0.1:8085/health",
                headers={}, body=b"", timeout=5.0, request_id="r-err",
            )
        self.assertEqual(resp.status, 500)
        self.assertLessEqual(len(resp.body), 64)


class TestBaseUrlValidation(unittest.TestCase):
    def test_loopback_http_is_allowed(self):
        for url in (
            "http://127.0.0.1:8085",
            "http://localhost:8085",
            "http://[::1]:8085",
            "http://127.0.0.2:9",
        ):
            with self.subTest(url=url):
                adapter = rba.RemoteBasaltAdapter(base_url=url, transport=rba.MockTransport())
                self.assertTrue(adapter.base_url.startswith("http"))

    def test_https_is_allowed_off_loopback(self):
        adapter = rba.RemoteBasaltAdapter(
            base_url="https://gpu.example.com:8443/", transport=rba.MockTransport()
        )
        self.assertEqual(adapter.base_url, "https://gpu.example.com:8443")

    def test_bad_base_urls_are_rejected(self):
        # Should-fix #3: scheme, host and userinfo are validated at construction.
        for url in (
            "ftp://127.0.0.1",
            "file:///etc/passwd",
            "gpu.example.com",
            "http://gpu.example.com",              # plain http off loopback
            "https://user:pass@gpu.example.com",   # userinfo / credentials
            "",
            None,
        ):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    rba.RemoteBasaltAdapter(base_url=url, transport=rba.MockTransport())


def _fake_pid_checker(alive: set[int]):
    return lambda pid: pid in alive


class TestPerNodeSlots(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wp1j57-slots-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(str(self.tmp), ignore_errors=True))
        self.runs = self.tmp / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        # Hermetic config roots: no test ever reads the live ~/.claude state or
        # the repo's wolfepack.config.yaml. Every slot claim below also passes
        # explicit caps (``**self.caps``) so acquire never falls through to a
        # config-file read; the *default* caps are asserted by the
        # read_rented_basalt_cap_config tests, which point those readers at
        # these same temp dirs.
        self.home = self.tmp / "claude-home"
        self.repo = self.tmp / "repo-root"
        self.home.mkdir(parents=True, exist_ok=True)
        self.repo.mkdir(parents=True, exist_ok=True)
        self.caps = {"cap": 4, "builder_cap": 2, "reviewer_cap": 2}
        self.alive = {1, 2, 3, 4, 5, 6, 7, 8, 9}
        self.checker = _fake_pid_checker(self.alive)

    def test_local_default_is_unchanged(self):
        # Existing behaviour: local node, its own 4-slot dir.
        outcome = bs.acquire_slot_detailed(
            self.runs, "run-1", "local-basalt", role="pup",
            pid=1, pid_checker=self.checker, node_id=None, **self.caps,
        )
        self.assertTrue(outcome["acquired"])
        self.assertEqual(outcome["node_id"], bs.NODE_ID_LOCAL)
        self.assertTrue((self.runs / bs.SLOTS_DIRNAME / "slot-1.lock").exists())

    def test_rented_model_routes_to_rented_node(self):
        outcome = bs.acquire_slot_detailed(
            self.runs, "run-r", "rented-basalt/qwen4-35b-a3b", role="pup",
            pid=1, pid_checker=self.checker, **self.caps,
        )
        self.assertTrue(outcome["acquired"])
        self.assertEqual(outcome["node_id"], bs.NODE_ID_RENTED)
        self.assertTrue((self.runs / bs.RENTED_SLOTS_DIRNAME / "slot-1.lock").exists())

    def test_per_node_2b2r_caps_are_independent(self):
        # Fill the local node: 2 builders + 2 reviewers = 4 slots.
        for i, role in enumerate(("pup", "pup", "reviewer", "reviewer"), start=1):
            res = bs.acquire_slot_detailed(
                self.runs, f"local-{i}", "local-basalt", role=role,
                pid=i, pid_checker=self.checker, node_id=bs.NODE_ID_LOCAL, **self.caps,
            )
            self.assertTrue(res["acquired"], role)
        # Local node is now full.
        denied = bs.acquire_slot_detailed(
            self.runs, "local-5", "local-basalt", role="pup",
            pid=5, pid_checker=self.checker, node_id=bs.NODE_ID_LOCAL, **self.caps,
        )
        self.assertFalse(denied["acquired"])
        self.assertEqual(denied["denied_reason"], bs.SPILLOVER_REASON_BUILDER_CAP_REACHED)
        # The rented node still has its own full 2B/2R pool.
        rented = bs.acquire_slot_detailed(
            self.runs, "rented-1", "rented-basalt", role="pup",
            pid=6, pid_checker=self.checker, node_id=bs.NODE_ID_RENTED, **self.caps,
        )
        self.assertTrue(rented["acquired"])
        self.assertEqual(rented["total_cap"], 4)

    def test_rented_node_2b2r_caps(self):
        for i, role in enumerate(("pup", "pup"), start=1):
            res = bs.acquire_slot_detailed(
                self.runs, f"r-b-{i}", "rented-basalt", role="pup",
                pid=i, pid_checker=self.checker, node_id=bs.NODE_ID_RENTED, **self.caps,
            )
            self.assertTrue(res["acquired"], role)
        # Third builder on the rented node is denied at the builder cap.
        denied = bs.acquire_slot_detailed(
            self.runs, "r-b-3", "rented-basalt", role="pup",
            pid=3, pid_checker=self.checker, node_id=bs.NODE_ID_RENTED, **self.caps,
        )
        self.assertFalse(denied["acquired"])
        self.assertEqual(denied["denied_reason"], bs.SPILLOVER_REASON_BUILDER_CAP_REACHED)
        # Two reviewers still fit; a third is denied at the reviewer cap.
        for i in (4, 5):
            res = bs.acquire_slot_detailed(
                self.runs, f"r-rv-{i}", "rented-basalt", role="reviewer",
                pid=i, pid_checker=self.checker, node_id=bs.NODE_ID_RENTED, **self.caps,
            )
            self.assertTrue(res["acquired"], i)
        denied_rev = bs.acquire_slot_detailed(
            self.runs, "r-rv-6", "rented-basalt", role="reviewer",
            pid=6, pid_checker=self.checker, node_id=bs.NODE_ID_RENTED, **self.caps,
        )
        self.assertFalse(denied_rev["acquired"])
        self.assertEqual(denied_rev["denied_reason"], bs.SPILLOVER_REASON_REVIEWER_CAP_REACHED)

    def test_fifth_concurrent_on_rented_node_is_refused(self):
        # Fill the rented node's 4-slot envelope: 2 builders + 2 reviewers.
        for i, role in enumerate(("pup", "pup", "reviewer", "reviewer"), start=1):
            res = bs.acquire_slot_detailed(
                self.runs, f"r-five-{i}", "rented-basalt", role=role,
                pid=i, pid_checker=self.checker, node_id=bs.NODE_ID_RENTED, **self.caps,
            )
            self.assertTrue(res["acquired"], role)
        # A 5th builder is refused at the builder cap ...
        fifth_builder = bs.acquire_slot_detailed(
            self.runs, "r-five-b", "rented-basalt", role="pup",
            pid=5, pid_checker=self.checker, node_id=bs.NODE_ID_RENTED, **self.caps,
        )
        self.assertFalse(fifth_builder["acquired"])
        self.assertEqual(fifth_builder["denied_reason"], bs.SPILLOVER_REASON_BUILDER_CAP_REACHED)
        # ... and any 5th concurrent claim is refused at the node total cap.
        fifth_any = bs.acquire_slot_detailed(
            self.runs, "r-five-x", "rented-basalt", role=None,
            pid=5, pid_checker=self.checker, node_id=bs.NODE_ID_RENTED, **self.caps,
        )
        self.assertFalse(fifth_any["acquired"])
        self.assertEqual(fifth_any["denied_reason"], bs.SPILLOVER_REASON_CAP_REACHED)
        # The second node adds capacity only *inside* the envelope: the global
        # 10-agent ceiling is enforced in TestMultiNodeSplit, never raised here.

    def test_rented_cap_never_exceeds_safe_four(self):
        # M1: the clamp is the *rented* 4-slot envelope — env layers asking for
        # more are pulled back to 4, not to the 12-slot local ceiling.
        cfg = bs.read_rented_basalt_cap_config(
            env={
                "WOLFE_RENTED_BASALT_MAX_CONCURRENT": "99",
                "WOLFE_RENTED_BASALT_MAX_BUILDERS": "50",
                "WOLFE_RENTED_BASALT_MAX_REVIEWERS": "50",
            },
            claude_home=self.home, repo_root=self.repo, wolfeden_cfg={}, fleet_policy_cfg={},
        )
        self.assertEqual(cfg["max_concurrent"], bs.DEFAULT_RENTED_BASALT_MAX_CONCURRENT)
        self.assertLessEqual(cfg["max_builders"], bs.DEFAULT_RENTED_BASALT_MAX_CONCURRENT)
        self.assertLessEqual(cfg["max_reviewers"], bs.DEFAULT_RENTED_BASALT_MAX_CONCURRENT)

    def test_rented_cap_yaml_layer_is_clamped_to_four(self):
        # M1: the hand-edited YAML layer cannot widen the rented pool past the
        # envelope either, and the role caps stay within the node total.
        (self.repo / "wolfepack.config.yaml").write_text(
            "rented_basalt_pup_cap: 12\n"
            "rented_basalt_max_builders: 9\n"
            "rented_basalt_max_reviewers: 9\n",
            encoding="utf-8",
        )
        cfg = bs.read_rented_basalt_cap_config(
            env={}, claude_home=self.home, repo_root=self.repo, wolfeden_cfg={}, fleet_policy_cfg={},
        )
        self.assertEqual(cfg["max_concurrent"], bs.DEFAULT_RENTED_BASALT_MAX_CONCURRENT)
        self.assertEqual(cfg["max_builders"], bs.DEFAULT_RENTED_BASALT_MAX_CONCURRENT)
        self.assertEqual(cfg["max_reviewers"], bs.DEFAULT_RENTED_BASALT_MAX_CONCURRENT)

    def test_rented_default_disabled(self):
        cfg = bs.read_rented_basalt_cap_config(
            env={}, claude_home=self.home, repo_root=self.repo, wolfeden_cfg={}, fleet_policy_cfg={},
        )
        self.assertFalse(cfg["enabled"])

    def test_rented_enabled_via_fleet_policy(self):
        cfg = bs.read_rented_basalt_cap_config(
            env={}, claude_home=self.home, repo_root=self.repo, wolfeden_cfg={},
            fleet_policy_cfg={"rented_basalt_enabled": True},
        )
        self.assertTrue(cfg["enabled"])

    def test_rented_enabled_via_canonical_node_policy(self):
        for policy, expected in (("off", False), ("overflow", True), ("parallel", True)):
            with self.subTest(policy=policy):
                cfg = bs.read_rented_basalt_cap_config(
                    env={}, claude_home=self.home, repo_root=self.repo, wolfeden_cfg={},
                    fleet_policy_cfg={"rented_node_policy": policy},
                )
                self.assertEqual(cfg["enabled"], expected)

    def test_rented_node_policy_env_override(self):
        cfg = bs.read_rented_basalt_cap_config(
            env={"WOLFEPACK_RENTED_NODE_POLICY": "parallel"},
            claude_home=self.home, repo_root=self.repo, wolfeden_cfg={},
            fleet_policy_cfg={"rented_node_policy": "off"},
        )
        self.assertTrue(cfg["enabled"])

    def test_inspect_scopes_by_node(self):
        bs.acquire_slot_detailed(
            self.runs, "l1", "local-basalt", role="pup", pid=1,
            pid_checker=self.checker, node_id=bs.NODE_ID_LOCAL, **self.caps,
        )
        bs.acquire_slot_detailed(
            self.runs, "r1", "rented-basalt", role="pup", pid=2,
            pid_checker=self.checker, node_id=bs.NODE_ID_RENTED, **self.caps,
        )
        local_view = bs.inspect_active_slots(self.runs, pid_checker=self.checker, node_id=bs.NODE_ID_LOCAL)
        rented_view = bs.inspect_active_slots(self.runs, pid_checker=self.checker, node_id=bs.NODE_ID_RENTED)
        self.assertEqual(local_view["total_active"], 1)
        self.assertEqual(rented_view["total_active"], 1)
        self.assertEqual(local_view["node_id"], bs.NODE_ID_LOCAL)
        self.assertEqual(rented_view["node_id"], bs.NODE_ID_RENTED)

    def test_rented_model_helpers(self):
        self.assertTrue(bs.is_rented_basalt_model("rented-basalt"))
        self.assertTrue(bs.is_rented_basalt_model("rented-basalt/qwen4-35b-a3b"))
        self.assertFalse(bs.is_rented_basalt_model("local-basalt"))
        self.assertFalse(bs.is_basalt_model("rented-basalt/qwen4-35b-a3b"))
        self.assertTrue(bs.is_basalt_class_model("rented-basalt"))
        self.assertTrue(bs.is_basalt_class_model("local-basalt"))

    def test_local_swap_hold_does_not_block_rented(self):
        bs.set_swap_hold(self.runs, target_mode="performance", node_id=bs.NODE_ID_LOCAL, pid=1)
        # Local node is held; the rented node is unaffected.
        local = bs.acquire_slot_detailed(
            self.runs, "l-hold", "local-basalt", role="pup", pid=1,
            pid_checker=self.checker, node_id=bs.NODE_ID_LOCAL, **self.caps,
        )
        self.assertFalse(local["acquired"])
        self.assertEqual(local["denied_reason"], bs.SPILLOVER_REASON_ENGINE_SWAP_DRAINING)
        rented = bs.acquire_slot_detailed(
            self.runs, "r-hold", "rented-basalt", role="pup", pid=2,
            pid_checker=self.checker, node_id=bs.NODE_ID_RENTED, **self.caps,
        )
        self.assertTrue(rented["acquired"])


# ---------------------------------------------------------------------------
# 7. Multi-node split never loosens the global ceiling
# ---------------------------------------------------------------------------


class TestMultiNodeSplit(unittest.TestCase):
    def test_off_policy_is_local_only(self):
        res = fp.compute_worker_split_multi_node(6, rented_policy="off")
        self.assertEqual(res["rented_pups"], 0)
        self.assertEqual(res["local_pups"], 4)
        self.assertEqual(res["spillover_pups"], 2)

    def test_overflow_uses_rented_node(self):
        res = fp.compute_worker_split_multi_node(6, rented_policy="overflow")
        self.assertEqual(res["local_pups"], 4)
        self.assertEqual(res["rented_pups"], 2)
        self.assertEqual(res["total_active_workers"], 6)

    def test_unhealthy_rented_node_falls_back(self):
        res = fp.compute_worker_split_multi_node(6, rented_policy="overflow", rented_healthy=False)
        self.assertEqual(res["rented_pups"], 0)
        self.assertEqual(res["spillover_pups"], 2)
        self.assertIn("rented_node_unhealthy", [w["code"] for w in res["warnings"]])

    def test_budget_exhausted_rented_node_falls_back(self):
        res = fp.compute_worker_split_multi_node(6, rented_policy="overflow", rented_budget_ok=False)
        self.assertEqual(res["rented_pups"], 0)
        self.assertIn("rented_budget_exhausted", [w["code"] for w in res["warnings"]])

    def test_global_ceiling_is_never_exceeded(self):
        # 12 desired with both nodes: total active workers must stay <= 10.
        res = fp.compute_worker_split_multi_node(12, rented_policy="parallel")
        self.assertLessEqual(res["total_active_workers"], 10)
        self.assertEqual(res["max_total_active_agents"], 10)
        self.assertEqual(res["local_pups"] + res["rented_pups"], res["total_active_workers"])

    def test_rented_cap_is_four_per_node(self):
        res = fp.compute_worker_split_multi_node(
            12, rented_policy="parallel", max_total_active_agents=20,
        )
        self.assertLessEqual(res["rented_pups"], 4)
        self.assertLessEqual(res["local_pups"], 4)

    def test_off_policy_matches_single_node_split(self):
        # The off policy must be a no-op vs. the existing single-node math.
        single = fp.compute_worker_split(7, basalt_cap=4)
        multi = fp.compute_worker_split_multi_node(7, rented_policy="off")
        self.assertEqual(multi["local_pups"], single["basalt_pups"])
        self.assertEqual(multi["spillover_pups"], single["spillover_pups"])
        self.assertEqual(multi["queued_pups"], single["queued_pups"])

    def test_default_policy_keys_present_and_off(self):
        for key, value in (
            ("rented_node_policy", "off"),
            ("rented_basalt_pup_cap", 4),
            ("rented_basalt_builders", 2),
            ("rented_basalt_reviewers", 2),
            ("rented_budget_cap_usd", 20.0),
            ("rented_max_wall_hours", 24.0),
        ):
            with self.subTest(key=key):
                self.assertEqual(fp.DEFAULT_FLEET_POLICY[key], value)

    def test_policy_validation_rejects_oversized_rented_cap(self):
        with self.assertRaises(ValueError):
            fp.validate_policy_patch({"rented_basalt_pup_cap": 8})

    def test_policy_validation_accepts_rented_keys(self):
        clean, _warnings = fp.validate_policy_patch(
            {"rented_node_policy": "overflow", "rented_basalt_pup_cap": 3, "rented_budget_cap_usd": 12.5}
        )
        self.assertEqual(clean["rented_node_policy"], "overflow")
        self.assertEqual(clean["rented_basalt_pup_cap"], 3)
        self.assertEqual(clean["rented_budget_cap_usd"], 12.5)

    def test_policy_validation_maps_bool_to_overflow(self):
        clean, _warnings = fp.validate_policy_patch({"rented_node_policy": True})
        self.assertEqual(clean["rented_node_policy"], "overflow")
        clean_off, _w = fp.validate_policy_patch({"rented_node_policy": False})
        self.assertEqual(clean_off["rented_node_policy"], "off")


if __name__ == "__main__":
    unittest.main()
