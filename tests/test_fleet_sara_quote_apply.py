"""Hermetic tests for Fleet Capacity Phase 3 -- the Sara quote/apply flow (wp-4yc.4).

Covers, per the Pup brief, four areas:

1. ``TestSaraQuoteJsonContract`` -- the stateless ``fleet_quote.v1`` JSON
   contract: schema/read-only flags, deterministic ids and hashes, TTL
   handling, byte-identical repeats, key-order-independent patch hashing,
   ``before_vs_after`` deltas (ETA, quota runway, local-Basalt slots vs
   OpenRouter spillover + USD cost), Tier-3 detection that must NOT fail
   the read-only quote (unsafe Basalt cap, human-only project), Sara brief /
   dispatch card content, strict invalid-patch rejection, zero disk writes.
2. ``TestFleetApplyAndAuditUnit`` -- engine-level apply/audit: sandboxed and
   env-overridden audit paths, corrupt-tolerant newest-first audit reads, the
   confirmation / stale-hash / unsafe-cap gates (each with zero writes),
   exact dry-run payloads, atomic UTF-8/LF policy persistence that never
   stores the control key, the immutable JSONL audit trail and the
   acknowledged unsafe-cap apply.
3. ``TestFleetSaraQuoteAndApplyHttpApi`` -- a real hermetic ``WolfeDenServer``
   on an ephemeral loopback port: quote access per caller class (human, Den
   Lead scope header + authenticated Den Lead Bearer, Alpha/Beta thread-id +
   Bearer), 401 on invalid Bearer, Tier-3 403 gates for every agent/non-human
   caller on apply and PATCH policy, the 400/409 apply errors over HTTP, the
   dry-run route, a full quote -> apply -> stale re-submit -> audit round
   trip, audit ``limit`` validation and DEMO_MODE that never touches disk.
4. ``TestFleetApplyUiAndController`` -- Node.js verification against the real
   ``packages/wolfeden/index.html``: ``node --check`` on every inline script,
   Phase 3 exports/banner/CSS/wiring hooks, and the controller state machine
   under a mocked fetch (audit preload, diff -> confirm, unsafe ack gate,
   double-click guard, stale 409 recovery, success refresh, XSS escaping).

Every test installs ``tests._isolation.install_test_sandbox()`` (done at
import below), then works inside its own ``tempfile.mkdtemp`` root removed
in cleanup. No live home state is read or mutated; the only network traffic
is the throwaway localhost HTTP server on an ephemeral port.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
INDEX_HTML = WOLFEDEN_DIR / "index.html"
for _p in (str(WOLFEDEN_DIR), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tests._isolation import (  # noqa: E402
    get_sandbox_root,
    install_test_sandbox,
    is_under_live_home_state,
)

install_test_sandbox()

import fleet_planner as fp  # noqa: E402
import server as _srv  # noqa: E402

# Fixed epoch so every time-derived field is deterministic.
NOW = 1_760_000_000.0

# The normalized default policy every degraded/missing read falls back to.
EXPECTED_POLICY = {
    "basalt_pup_cap": 4,
    "max_basalt_builders": 2,
    "max_basalt_reviewers": 2,
    "max_total_active_agents": 10,
    "builder_spillover_policy": "queue",
    "allow_openrouter_spillover": True,
    "allow_den_lead_engine_switch": False,
    "spillover_model": "helium",
    "spillover_chain": ["helium", "qwen4", "deepseek", "glm"],
    "target_beta_cap": 3,
    "max_total_seats": 20,
    "max_pups_per_beta": 2,
    "tight_headroom_ratio": 1.15,
    "rented_node_policy": "off",
    "rented_basalt_pup_cap": 4,
    "rented_basalt_builders": 2,
    "rented_basalt_reviewers": 2,
    "rented_budget_cap_usd": 20.0,
    "rented_max_wall_hours": 24.0,
}

HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
HEX16_RE = re.compile(r"^[0-9a-f]{16}$")
QUOTE_ID_RE = re.compile(r"^fq_[0-9a-f]{16}$")
ISO_Z_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
AUDIT_ID_RE = re.compile(r"^fa_[0-9a-f]{12}$")

# ---------------------------------------------------------------------------
# Fixture builders (same shapes as tests/test_fleet_planner.py)
# ---------------------------------------------------------------------------


def _session(sid, role, *, status="running", **extra):
    """A session row; ``status='running'`` + no terminal evidence == active."""
    row = {"id": sid, "status": status, "role": role}
    row.update(extra)
    return row


def _chain_entry(pack_id, platform, *, active=False, used_pct=None, burn=None,
                 days_to_reset=None, exhausted=False, has_cap=None, **extra):
    """One priority-chain entry shaped like the server's spend-guard rows."""
    entry = {
        "pack_id": pack_id,
        "pack_name": pack_id.replace("-", " ").title(),
        "platform": platform,
        "platform_label": platform,
        "priority": 1,
        "is_active": active,
        "is_primary": active,
        "enabled": True,
        "exhausted": exhausted,
        "healthy": not exhausted,
    }
    if used_pct is not None:
        entry["seven_day_pct"] = used_pct
    if burn is not None:
        entry["burn_rate_pct_per_day"] = burn
    if days_to_reset is not None:
        entry["days_to_reset"] = days_to_reset
    if has_cap is not None:
        entry["has_quota_cap"] = has_cap
    entry.update(extra)
    return entry


def _healthy_guard():
    """A calm capped Claude pack with plenty of quota headroom."""
    return {
        "active_pack": {
            "id": "claude-main",
            "name": "Claude Main",
            "platform": "claude",
            "platform_label": "Claude",
        },
        "priority_chain": [
            _chain_entry(
                "claude-main", "claude", active=True,
                used_pct=12.0, burn=3.0, days_to_reset=6.0,
            ),
        ],
        "effective_low_spend": False,
    }


def _base_sessions():
    """One Alpha + two Betas, no Basalt Pups active (clean slot math)."""
    return [
        _session("thr-alpha-1", "alpha", provider_id="claude",
                 project_id="proj_alpha"),
        _session("beta-1", "beta", provider_id="antigravity",
                 project_id="proj_alpha"),
        _session("beta-2", "beta", provider_id="antigravity"),
    ]


def _parse_iso_z(text):
    return datetime.fromisoformat(str(text).replace("Z", "+00:00"))


def _warn_codes(warnings):
    """Warning codes from a list that may hold dicts or plain strings."""
    return [w.get("code") if isinstance(w, dict) else w for w in warnings or []]


def _tree(root):
    """Every path under ``root`` (sorted), for zero-write comparisons."""
    return sorted(str(p.relative_to(root)) for p in pathlib.Path(root).rglob("*"))


class _Phase3TestBase(unittest.TestCase):
    """Common sandbox + temp-dir plumbing (policy AND audit overrides)."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-fleet-p3-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        self.policy_path = self.tmp / "fleet-policy.json"
        self.audit_path = self.tmp / "fleet-apply-audit.jsonl"
        patcher = mock.patch.dict(os.environ, {
            "WOLFEPACK_FLEET_POLICY_FILE": str(self.policy_path),
            "WOLFEPACK_FLEET_AUDIT_FILE": str(self.audit_path),
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def assertNoStateFiles(self) -> None:
        """Zero writes: neither the policy file nor the audit file exists."""
        self.assertFalse(self.policy_path.exists(), "policy file was written")
        self.assertFalse(self.audit_path.exists(), "audit file was written")

# ---------------------------------------------------------------------------
# 1. The fleet_quote.v1 JSON contract (pure engine, hermetic, zero-write)
# ---------------------------------------------------------------------------


class TestSaraQuoteJsonContract(_Phase3TestBase):
    def _snapshot(self, projects=None, policy=None):
        return fp.build_fleet_snapshot(
            sessions=_base_sessions(), spend_guard=_healthy_guard(),
            projects=projects, policy=policy, now_epoch=NOW,
        )

    def _quote(self, request, snap=None, policy=None):
        if snap is None:
            snap = self._snapshot(policy=policy)
        return fp.build_fleet_quote(
            request, snapshot=snap, pace=snap.get("pace"),
            policy=policy, now_epoch=NOW,
        )

    # -- contract shape -------------------------------------------------------

    def test_schema_read_only_and_deterministic_ids(self):
        q = self._quote({"work_size": "task", "bead_count": 4, "est_pups": 8})
        self.assertEqual(q["schema_version"], "fleet_quote.v1")
        self.assertIs(q["read_only"], True)
        self.assertIs(q["ok"], True)
        self.assertRegex(q["quote_id"], QUOTE_ID_RE)
        self.assertRegex(q["quote_hash"], HEX64_RE)
        self.assertRegex(q["policy_fingerprint"], HEX16_RE)
        self.assertEqual(
            q["policy_fingerprint"],
            fp.compute_policy_fingerprint(EXPECTED_POLICY),
        )
        self.assertEqual(q["ttl_seconds"], 900)
        self.assertRegex(q["expires_at"], ISO_Z_RE)
        self.assertRegex(q["generated_at"], ISO_Z_RE)
        delta = _parse_iso_z(q["expires_at"]) - _parse_iso_z(q["generated_at"])
        self.assertEqual(delta, timedelta(seconds=900))
        self.assertEqual(q["actor_scope"], "human")
        self.assertIs(q["guardrails"]["requires_human_confirmation"], True)

    def test_identical_inputs_are_byte_identical(self):
        req = {"work_size": "feature", "bead_count": 6, "est_pups": 4,
               "proposed_policy_patch": {"target_beta_cap": 4}}
        snap = self._snapshot()
        r1 = fp.build_fleet_quote(req, snapshot=snap, pace=snap["pace"],
                                  policy=None, now_epoch=NOW)
        r2 = fp.build_fleet_quote(req, snapshot=snap, pace=snap["pace"],
                                  policy=None, now_epoch=NOW)
        self.assertEqual(r1, r2)
        self.assertEqual(json.dumps(r1, sort_keys=True),
                         json.dumps(r2, sort_keys=True))
        self.assertEqual(r1["quote_id"], r2["quote_id"])
        self.assertEqual(r1["quote_hash"], r2["quote_hash"])
        # Wall-clock fields move with the epoch; the content hash does not
        # (quote_hash binds policy + patch only), so it stays identical.
        r3 = fp.build_fleet_quote(req, snapshot=snap, pace=snap["pace"],
                                  policy=None, now_epoch=NOW + 60)
        self.assertNotEqual(r3["generated_at"], r1["generated_at"])
        self.assertEqual(r3["quote_hash"], r1["quote_hash"])

    def test_custom_ttl_is_honored_and_bounds_rejected(self):
        q = self._quote({"work_size": "task", "bead_count": 2, "est_pups": 2,
                         "ttl_seconds": 3600})
        self.assertEqual(q["ttl_seconds"], 3600)
        delta = _parse_iso_z(q["expires_at"]) - _parse_iso_z(q["generated_at"])
        self.assertEqual(delta, timedelta(seconds=3600))
        # Outside the 60..86400 window (or not an int): invalid.
        for bad in (10, 86401, "abc"):
            with self.assertRaises(ValueError, msg="ttl=%r" % (bad,)):
                self._quote({"work_size": "task", "ttl_seconds": bad})

    def test_key_order_independent_patch_hash(self):
        snap = self._snapshot()
        base = {"work_size": "task", "bead_count": 4, "est_pups": 8}
        qa = fp.build_fleet_quote(
            dict(base, proposed_policy_patch={"target_beta_cap": 4,
                                              "spillover_model": "deepseek"}),
            snapshot=snap, pace=snap["pace"], policy=None, now_epoch=NOW)
        qb = fp.build_fleet_quote(
            dict(base, proposed_policy_patch={"spillover_model": "deepseek",
                                              "target_beta_cap": 4}),
            snapshot=snap, pace=snap["pace"], policy=None, now_epoch=NOW)
        self.assertEqual(qa["quote_hash"], qb["quote_hash"])
        self.assertEqual(qa["proposed_policy_patch"], qb["proposed_policy_patch"])
        self.assertEqual(json.dumps(qa, sort_keys=True),
                         json.dumps(qb, sort_keys=True))

    def test_changed_live_policy_changes_fingerprint_and_hash(self):
        req = {"work_size": "task", "bead_count": 3, "est_pups": 3}
        snap0 = self._snapshot()
        snap1 = self._snapshot(policy={"target_beta_cap": 5})
        q0 = fp.build_fleet_quote(req, snapshot=snap0, pace=snap0["pace"],
                                  policy=None, now_epoch=NOW)
        q1 = fp.build_fleet_quote(req, snapshot=snap1, pace=snap1["pace"],
                                  policy={"target_beta_cap": 5}, now_epoch=NOW)
        self.assertNotEqual(q0["policy_fingerprint"], q1["policy_fingerprint"])
        self.assertNotEqual(q0["quote_hash"], q1["quote_hash"])
        self.assertRegex(q1["policy_fingerprint"], HEX16_RE)
        # Same policy in -> same 16-hex fingerprint out (deterministic).
        again = fp.compute_policy_fingerprint({"target_beta_cap": 5})
        self.assertEqual(again, q1["policy_fingerprint"])

    # -- before_vs_after deltas ------------------------------------------------

    def test_before_vs_after_cap_raise_moves_work_off_spillover(self):
        req = {"work_size": "task", "bead_count": 4, "est_pups": 8,
               "proposed_policy_patch": {"basalt_pup_cap": 6}}
        q = self._quote(req)
        bva = q["before_vs_after"]
        self.assertEqual(bva["changed_keys"], ["basalt_pup_cap"])
        self.assertEqual(bva["current_policy"], EXPECTED_POLICY)
        self.assertEqual(bva["proposed_policy"]["basalt_pup_cap"], 6)
        workers = bva["workers"]
        # 4 local-Basalt slots vs 6: the overflow moves from OpenRouter to
        # local, so the spillover count and its USD cost both drop.
        self.assertEqual(workers["safe_basalt_cap"], 4)
        self.assertEqual(workers["basalt_cap_before"], 4)
        self.assertEqual(workers["basalt_cap_after"], 6)
        self.assertEqual(workers["spillover_pups_before"], 4)
        self.assertEqual(workers["spillover_pups_after"], 2)
        self.assertEqual(workers["spillover_model_before"], "helium")
        self.assertEqual(workers["spillover_model_after"], "helium")
        self.assertAlmostEqual(workers["spillover_usd_before"], 0.0,
                               places=6)
        self.assertAlmostEqual(workers["spillover_usd_after"], 0.0,
                               places=6)
        self.assertAlmostEqual(
            workers["spillover_usd_delta"],
            workers["spillover_usd_after"] - workers["spillover_usd_before"],
            places=4)
        self.assertIs(workers["kv_thrash_risk"], True)
        # The ETA delta is consistent with the two simulated runs.
        eta = bva["eta_hours"]
        self.assertAlmostEqual(eta["delta"], eta["after"] - eta["before"],
                               places=2)

    def test_before_vs_after_beta_and_model_patch(self):
        req = {"work_size": "feature", "bead_count": 6, "est_pups": 6,
               "proposed_policy_patch": {"target_beta_cap": 5,
                                         "spillover_model": "deepseek"}}
        q = self._quote(req)
        bva = q["before_vs_after"]
        self.assertEqual(bva["changed_keys"],
                         ["spillover_model", "target_beta_cap"])
        # before_vs_after carries the current/proposed policies (the per-key
        # diff pairs live in the apply response, asserted in Class 2).
        self.assertEqual(bva["current_policy"]["target_beta_cap"], 3)
        self.assertEqual(bva["proposed_policy"]["target_beta_cap"], 5)
        self.assertEqual(bva["current_policy"]["spillover_model"], "helium")
        self.assertEqual(bva["proposed_policy"]["spillover_model"],
                         "deepseek")
        self.assertEqual(bva["workers"]["spillover_model_after"], "deepseek")
        runway = bva["quota_runway"]
        for key in ("before_pace_status", "after_pace_status",
                    "before_quota_delta_pct", "after_quota_delta_pct",
                    "quota_delta_pct_diff", "reset_window_safe_before",
                    "reset_window_safe_after"):
            self.assertIn(key, runway, "missing quota_runway key " + key)

    # -- Tier-3 detection must NOT fail the read-only quote --------------------

    def test_unsafe_basalt_cap_detected_read_only(self):
        req = {"work_size": "task", "bead_count": 3, "est_pups": 3,
               "proposed_policy_patch": {"basalt_pup_cap": 6}}
        q = self._quote(req)
        # The quote succeeds read-only; it only FLAGs the Tier-3 risk.
        self.assertIs(q["read_only"], True)
        self.assertIs(q["ok"], True)
        guardrails = q["guardrails"]
        self.assertIs(guardrails["requires_unsafe_basalt_ack"], True)
        self.assertIn("tier3_unsafe_basalt_cap",
                      _warn_codes(guardrails["tier3_flags"]))
        self.assertIn("tier3_unsafe_basalt_cap", _warn_codes(q["warnings"]))
        self.assertIs(q["before_vs_after"]["workers"]["kv_thrash_risk"], True)
        # The alias is normalized to the canonical key: same quote_hash.
        qa = self._quote(dict(req, proposed_policy_patch={
            "local_basalt_max_concurrent": 6}))
        self.assertEqual(qa["quote_hash"], q["quote_hash"])
        self.assertEqual(qa["proposed_policy_patch"], {"basalt_pup_cap": 6})
        self.assertIs(qa["guardrails"]["requires_unsafe_basalt_ack"], True)
        # A safe cap never trips the ack gate.
        qs = self._quote(dict(req, proposed_policy_patch={"basalt_pup_cap": 4}))
        self.assertIs(qs["guardrails"]["requires_unsafe_basalt_ack"], False)
        self.assertNotIn("tier3_unsafe_basalt_cap",
                         _warn_codes(qs["guardrails"]["tier3_flags"]))

    def test_alias_conflict_is_rejected(self):
        with self.assertRaises(ValueError):
            self._quote({"work_size": "task", "proposed_policy_patch": {
                "basalt_pup_cap": 5, "local_basalt_max_concurrent": 6}})

    def test_human_only_project_flag(self):
        state = {"projects": [{"id": "proj_alpha", "slug": "alpha-repo",
                               "name": "Alpha Repo"}],
                 "thread_projects": {}}
        snap = self._snapshot(projects=state)
        row = snap["projects"][0]
        target = row.get("project_id") or row.get("id") or row.get("slug")
        self.assertTrue(target, "snapshot project row has no target key")
        req = {"work_size": "task", "bead_count": 2, "est_pups": 2,
               "target_project": target}

        snap_a = self._snapshot(projects=state)
        snap_a["projects"][0]["human_only"] = True
        qa = self._quote(req, snap=snap_a)
        self.assertIs(qa["read_only"], True)
        self.assertIs(qa["guardrails"]["human_only_project"], True)
        self.assertIn("tier3_human_only_project",
                      _warn_codes(qa["guardrails"]["tier3_flags"]))
        self.assertIn("tier3_human_only_project", _warn_codes(qa["warnings"]))

        snap_b = self._snapshot(projects=state)
        snap_b["projects"][0]["permission_delegation"] = {
            "mode": "human_only"}
        qb = self._quote(req, snap=snap_b)
        self.assertIs(qb["guardrails"]["human_only_project"], True)
        self.assertIn("tier3_human_only_project",
                      _warn_codes(qb["guardrails"]["tier3_flags"]))

        qc = self._quote(req)  # no human-only injection anywhere
        self.assertIs(qc["guardrails"]["human_only_project"], False)

    # -- Sara brief / dispatch card -------------------------------------------

    def test_sara_brief_and_dispatch_card(self):
        q = self._quote({"work_size": "task", "bead_count": 3, "est_pups": 3})
        brief = q["sara_brief"]
        self.assertIsInstance(brief["headline"], str)
        self.assertTrue(brief["headline"].strip())
        self.assertEqual(brief["summary"], q["rationale"])
        self.assertIsInstance(brief["markdown"], str)
        self.assertTrue(brief["markdown"].strip())
        self.assertEqual(brief["quote_id"], q["quote_id"])
        self.assertEqual(brief["quote_hash"], q["quote_hash"])
        self.assertIs(brief["requires_human_confirmation"], True)
        card = q["dispatch_card"]
        self.assertIs(card["read_only"], True)
        self.assertEqual(card["title"], brief["headline"])
        self.assertIsInstance(card["metrics"], list)
        self.assertIsInstance(card["warnings"], list)
        self.assertIsInstance(card["apply_hint"], str)
        self.assertIn("/api/fleet/apply", card["apply_hint"])
        # The top-level brief never pretends the quote can write anything.
        self.assertIs(q["read_only"], True)

    # -- strict validation ------------------------------------------------------

    def test_invalid_requests_and_patches_raise(self):
        base = {"work_size": "task", "bead_count": 2, "est_pups": 2}
        bad_requests = [
            dict(base, bogus_key=1),
            dict(base, proposed_policy_patch={"unknown_key": 1}),
            dict(base, proposed_policy_patch={"basalt_pup_cap": 0}),
            dict(base, proposed_policy_patch={"basalt_pup_cap": 13}),
            dict(base, proposed_policy_patch={"basalt_pup_cap": True}),
            dict(base, proposed_policy_patch={"basalt_pup_cap": "4"}),
            dict(base, proposed_policy_patch={"target_beta_cap": 0}),
            dict(base, proposed_policy_patch={"spillover_model": "gpt-5"}),
            dict(base,
                 proposed_policy_patch={"off_peak_discount_factor": "abc"}),
            dict(base, proposed_policy_patch="not-a-dict"),
        ]
        for bad in bad_requests:
            with self.assertRaises(ValueError, msg=str(bad)):
                self._quote(bad)

    # -- zero disk writes -------------------------------------------------------

    def test_quote_writes_zero_bytes_to_disk(self):
        root = get_sandbox_root()
        self.assertFalse(fp.DEFAULT_FLEET_POLICY_PATH.exists())
        self.assertFalse(fp.DEFAULT_FLEET_AUDIT_PATH.exists())
        before = _tree(root)
        req = {"work_size": "task", "bead_count": 4, "est_pups": 8,
               "proposed_policy_patch": {"basalt_pup_cap": 6}}
        self._quote(req)
        # The disk-free internal-snapshot path must not write either.
        fp.build_fleet_quote(req, snapshot=None, pace=None, policy=None,
                             now_epoch=NOW)
        self.assertEqual(_tree(root), before, "quote created/removed files")
        self.assertFalse(fp.DEFAULT_FLEET_POLICY_PATH.exists())
        self.assertFalse(fp.DEFAULT_FLEET_AUDIT_PATH.exists())
        self.assertNoStateFiles()

# ---------------------------------------------------------------------------
# 2. Engine-level apply + audit unit behavior
# ---------------------------------------------------------------------------


class TestFleetApplyAndAuditUnit(_Phase3TestBase):
    def _quote(self, patch=None, policy=None):
        req = {"work_size": "task", "bead_count": 3, "est_pups": 3}
        if patch is not None:
            req["proposed_policy_patch"] = patch
        snap = fp.build_fleet_snapshot(
            sessions=_base_sessions(), spend_guard=_healthy_guard(),
            projects=None, policy=policy, now_epoch=NOW)
        return fp.build_fleet_quote(req, snapshot=snap, pace=snap["pace"],
                                    policy=policy, now_epoch=NOW)

    def _apply(self, request):
        return fp.apply_fleet_policy(
            request, policy_path=self.policy_path, audit_path=self.audit_path,
            actor="human", actor_scope="human", now_epoch=NOW)

    # -- path resolution & audit reads -----------------------------------------

    def test_sandbox_redirects_default_paths_out_of_live_home(self):
        root = pathlib.Path(get_sandbox_root())
        with mock.patch.dict(os.environ):
            os.environ.pop("WOLFEPACK_FLEET_POLICY_FILE", None)
            os.environ.pop("WOLFEPACK_FLEET_AUDIT_FILE", None)
            self.assertEqual(fp.default_fleet_policy_path(),
                             fp.DEFAULT_FLEET_POLICY_PATH)
            self.assertEqual(fp.default_fleet_audit_path(),
                             fp.DEFAULT_FLEET_AUDIT_PATH)
        for p in (fp.DEFAULT_FLEET_POLICY_PATH, fp.DEFAULT_FLEET_AUDIT_PATH):
            self.assertFalse(is_under_live_home_state(p), str(p))
            self.assertTrue(str(p).startswith(str(root)), str(p))

    def test_env_override_moves_policy_and_audit_paths(self):
        self.assertEqual(str(fp.default_fleet_policy_path()),
                         str(self.policy_path))
        self.assertEqual(str(fp.default_fleet_audit_path()),
                         str(self.audit_path))

    def test_missing_audit_file_reads_empty_without_creating(self):
        missing = self.tmp / "nope" / "deeper" / "audit.jsonl"
        entries = fp.read_fleet_audit_entries(limit=10, path=missing)
        self.assertEqual(entries, [])
        self.assertFalse((self.tmp / "nope").exists(),
                         "read created missing parent directories")

    def test_audit_read_tolerates_corruption_and_orders_newest_first(self):
        good = [
            {"timestamp": "t1", "actor": "a1"},
            {"timestamp": "t2", "actor": "a2"},
            {"timestamp": "t3", "actor": "a3"},
        ]
        lines = ["", "   ", "{not json", "[1, 2]", "null"]
        for entry in good:
            lines.append(json.dumps(entry))
        self.audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        entries = fp.read_fleet_audit_entries(limit=50, path=self.audit_path)
        self.assertEqual([e["timestamp"] for e in entries],
                         ["t3", "t2", "t1"])
        self.assertEqual(
            [e["timestamp"] for e in
             fp.read_fleet_audit_entries(limit=2, path=self.audit_path)],
            ["t3", "t2"])
        self.assertEqual(
            fp.read_fleet_audit_entries(limit=0, path=self.audit_path), [])
        self.assertEqual(
            fp.read_fleet_audit_entries(limit=-3, path=self.audit_path), [])

    # -- the three gates (each must leave zero bytes behind) --------------------

    def test_confirm_required_zero_writes(self):
        q = self._quote({"target_beta_cap": 5})
        for body in (
            {"patch": {"target_beta_cap": 5}, "quote_hash": q["quote_hash"]},
            {"confirm": False, "patch": {"target_beta_cap": 5},
             "quote_hash": q["quote_hash"]},
        ):
            with self.assertRaises(fp.FleetApplyError) as ctx:
                self._apply(body)
            err = ctx.exception
            self.assertEqual(err.status_code, 400)
            self.assertEqual(err.code, "confirmation_required")
        self.assertNoStateFiles()

    def test_unsafe_cap_without_ack_rejected_zero_writes(self):
        q = self._quote({"basalt_pup_cap": 6})
        for patch in ({"basalt_pup_cap": 6},
                      {"local_basalt_max_concurrent": 6}):
            with self.assertRaises(fp.FleetApplyError) as ctx:
                self._apply({"confirm": True, "quote_hash": q["quote_hash"],
                             "patch": patch, "reason": "raise cap"})
            err = ctx.exception
            self.assertEqual(err.status_code, 400)
            self.assertEqual(err.code, "unsafe_basalt_cap_requires_ack")
            self.assertIn("allow_unsafe_basalt_cap", err.message)
        self.assertNoStateFiles()

    def test_stale_quote_hash_variants_rejected_zero_writes(self):
        # a. Bogus hash.
        with self.assertRaises(fp.FleetApplyError) as ctx:
            self._apply({"confirm": True, "quote_hash": "0" * 64,
                         "patch": {"target_beta_cap": 5}})
        err = ctx.exception
        self.assertEqual(err.status_code, 409)
        self.assertEqual(err.code, "stale_quote_hash")
        self.assertRegex(str(err.details.get("expected_quote_hash", "")),
                         HEX64_RE)
        self.assertNoStateFiles()
        # b. Tampered patch: the hash was computed for a different patch.
        q = self._quote({"target_beta_cap": 5})
        with self.assertRaises(fp.FleetApplyError) as ctx:
            self._apply({"confirm": True, "quote_hash": q["quote_hash"],
                         "patch": {"target_beta_cap": 6}})
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "stale_quote_hash")
        self.assertNoStateFiles()
        # c. Policy drift since the quote was taken.
        self.policy_path.write_text(
            json.dumps({"target_beta_cap": 6}), encoding="utf-8")
        with self.assertRaises(fp.FleetApplyError) as ctx:
            self._apply({"confirm": True, "quote_hash": q["quote_hash"],
                         "patch": {"target_beta_cap": 5}})
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertFalse(self.audit_path.exists())
        # The drifted policy file itself was not touched by the rejected call.
        self.assertEqual(json.loads(
            self.policy_path.read_text(encoding="utf-8"))["target_beta_cap"], 6)

    def test_missing_quote_hash_rejected_zero_writes(self):
        with self.assertRaises(fp.FleetApplyError) as ctx:
            self._apply({"confirm": True, "patch": {"target_beta_cap": 5}})
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.code, "quote_hash_required")
        self.assertNoStateFiles()

    def test_empty_patch_quote_hash_cannot_unlock_arbitrary_patch(self):
        # A quote with no proposed_policy_patch must NOT authorize an unquoted
        # mutation (including an unsafe cap raise).
        q_empty = fp.build_fleet_quote({"work_size": "task"}, now_epoch=NOW)
        with self.assertRaises(fp.FleetApplyError) as ctx:
            self._apply({
                "confirm": True,
                "quote_hash": q_empty["quote_hash"],
                "patch": {"basalt_pup_cap": 9, "allow_unsafe_basalt_cap": True},
            })
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "stale_quote_hash")
        self.assertNoStateFiles()

    def test_audit_append_failure_rolls_back_policy_write(self):
        # Case 1: no prior policy file -> file is unlinked on audit failure.
        q = self._quote({"target_beta_cap": 5})
        with mock.patch.object(
            fp, "append_fleet_audit_entry", side_effect=OSError("disk full")
        ):
            with self.assertRaises(RuntimeError):
                self._apply({
                    "confirm": True,
                    "quote_hash": q["quote_hash"],
                    "patch": {"target_beta_cap": 5},
                })
        # Policy file rolled back cleanly so no unaudited mutation remains.
        self.assertFalse(self.policy_path.exists())
        self.assertFalse(self.audit_path.exists())

        # Case 2: existing policy file -> exact prior bytes restored on audit failure.
        prior_doc = dict(fp.DEFAULT_FLEET_POLICY, target_beta_cap=4)
        prior_bytes = (json.dumps(prior_doc, indent=2) + "\n").encode("utf-8")
        self.policy_path.write_bytes(prior_bytes)
        q2 = self._quote({"target_beta_cap": 7}, policy=prior_doc)
        with mock.patch.object(
            fp, "append_fleet_audit_entry", side_effect=OSError("audit readonly")
        ):
            with self.assertRaises(RuntimeError):
                self._apply({
                    "confirm": True,
                    "quote_hash": q2["quote_hash"],
                    "patch": {"target_beta_cap": 7},
                })
        self.assertEqual(self.policy_path.read_bytes(), prior_bytes)
        self.assertEqual(fp.get_fleet_policy(self.policy_path)["target_beta_cap"], 4)
        self.assertFalse(self.audit_path.exists())

    def test_invalid_patch_rejected_zero_writes(self):
        with self.assertRaises(fp.FleetApplyError) as ctx:
            self._apply({"confirm": True, "patch": {"target_beta_cap": 0}})
        err = ctx.exception
        self.assertEqual(err.status_code, 400)
        self.assertEqual(err.code, "invalid_policy_patch")
        self.assertNoStateFiles()

    # -- dry run ------------------------------------------------------------------

    def test_dry_run_is_exact_and_writes_nothing(self):
        patch = {"target_beta_cap": 5, "spillover_model": "deepseek"}
        q = self._quote(patch)
        res = self._apply({"dry_run": True, "patch": patch,
                           "quote_hash": q["quote_hash"]})
        self.assertIs(res["applied"], False)
        self.assertIs(res["dry_run"], True)
        self.assertEqual(res["before"], EXPECTED_POLICY)
        self.assertEqual(res["after"],
                         dict(EXPECTED_POLICY, target_beta_cap=5,
                              spillover_model="deepseek"))
        self.assertEqual(res["changed_keys"],
                         ["spillover_model", "target_beta_cap"])
        self.assertEqual(res["diff"], {
            "target_beta_cap": {"before": 3, "after": 5},
            "spillover_model": {"before": "helium", "after": "deepseek"},
        })
        self.assertEqual(res["policy"], EXPECTED_POLICY)
        self.assertEqual(res["quote_hash"], q["quote_hash"])
        self.assertEqual(res["guardrail_warnings"], [])
        self.assertNoStateFiles()
        # No confirm and no hash: the dry run still previews.
        res2 = self._apply({"dry_run": True, "patch": {"target_beta_cap": 5}})
        self.assertIs(res2["applied"], False)
        self.assertNoStateFiles()
        # Unsafe cap + ack gate: the dry run previews the KV-thrash warning.
        res3 = self._apply({"dry_run": True, "patch": {
            "basalt_pup_cap": 5, "allow_unsafe_basalt_cap": True}})
        self.assertIs(res3["applied"], False)
        self.assertIn("basalt_kv_thrash",
                      _warn_codes(res3["guardrail_warnings"]))
        self.assertNoStateFiles()

    # -- confirmed apply ---------------------------------------------------------

    def test_confirmed_apply_persists_atomically_and_audits(self):
        patch = {"target_beta_cap": 5}
        q = self._quote(patch)
        res = self._apply({"confirm": True, "quote_hash": q["quote_hash"],
                           "quote_id": q["quote_id"], "patch": patch,
                           "reason": "Scale for sprint"})
        self.assertIs(res["applied"], True)
        self.assertIs(res["dry_run"], False)
        self.assertIs(res["demo_mode"], False)
        # Policy file: UTF-8, LF, no BOM, control key never persisted.
        raw = self.policy_path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BOM in policy")
        self.assertNotIn(b"\r\n", raw, "CRLF in policy file")
        self.assertNotIn(b"allow_unsafe_basalt_cap", raw)
        on_disk = json.loads(raw.decode("utf-8"))
        self.assertEqual(on_disk, dict(EXPECTED_POLICY, target_beta_cap=5))
        # The immutable audit entry.
        entry = res["audit_entry"]
        self.assertRegex(entry["audit_id"], AUDIT_ID_RE)
        self.assertRegex(entry["timestamp"], ISO_Z_RE)
        self.assertEqual(entry["actor"], "human")
        self.assertEqual(entry["actor_scope"], "human")
        self.assertEqual(entry["quote_id"], q["quote_id"])
        self.assertEqual(entry["quote_hash"], q["quote_hash"])
        self.assertEqual(
            entry["policy_fingerprint_before"],
            fp.compute_policy_fingerprint(EXPECTED_POLICY))
        self.assertEqual(
            entry["policy_fingerprint_after"],
            fp.compute_policy_fingerprint(dict(EXPECTED_POLICY,
                                               target_beta_cap=5)))
        self.assertEqual(entry["before"], EXPECTED_POLICY)
        self.assertEqual(entry["after"]["target_beta_cap"], 5)
        self.assertEqual(entry["changed_keys"], ["target_beta_cap"])
        self.assertEqual(entry["diff"],
                         {"target_beta_cap": {"before": 3, "after": 5}})
        self.assertEqual(entry["warnings"], [])
        self.assertEqual(entry["reason"], "Scale for sprint")
        self.assertIs(entry["demo_mode"], False)
        # Readable back through the engine: explicit path and env default.
        entries = fp.read_fleet_audit_entries(limit=5, path=self.audit_path)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["audit_id"], entry["audit_id"])
        entries2 = fp.read_fleet_audit_entries(limit=5)
        self.assertEqual(entries2[0]["audit_id"], entry["audit_id"])

    def test_unsafe_cap_with_ack_persists_and_warns(self):
        q = self._quote({"basalt_pup_cap": 6})
        res = self._apply({"confirm": True, "quote_hash": q["quote_hash"],
                           "patch": {"basalt_pup_cap": 6,
                                     "allow_unsafe_basalt_cap": True},
                           "reason": "KV thrash accepted"})
        self.assertIs(res["applied"], True)
        raw = self.policy_path.read_bytes()
        self.assertNotIn(b"allow_unsafe_basalt_cap", raw,
                         "control key must never persist")
        self.assertEqual(json.loads(raw.decode("utf-8"))["basalt_pup_cap"], 6)
        self.assertNotIn("allow_unsafe_basalt_cap", res["policy"])
        entry = res["audit_entry"]
        self.assertIn("basalt_kv_thrash", _warn_codes(entry["warnings"]))
        self.assertIs(entry["allow_unsafe_basalt_cap"], True)
        self.assertEqual(entry["after"]["basalt_pup_cap"], 6)
        self.assertIn("basalt_kv_thrash",
                      _warn_codes(res.get("guardrail_warnings")))

    def test_audit_appends_immutable_newest_first(self):
        q1 = self._quote({"target_beta_cap": 5})
        self._apply({"confirm": True, "quote_hash": q1["quote_hash"],
                     "patch": {"target_beta_cap": 5}, "reason": "first"})
        raw1 = self.audit_path.read_text(encoding="utf-8")
        q2 = self._quote({"target_beta_cap": 6},
                         policy=dict(EXPECTED_POLICY, target_beta_cap=5))
        self._apply({"confirm": True, "quote_hash": q2["quote_hash"],
                     "patch": {"target_beta_cap": 6}, "reason": "second"})
        raw2 = self.audit_path.read_text(encoding="utf-8")
        # Append-only: the first run's bytes are a prefix of the second's.
        self.assertTrue(raw2.startswith(raw1), "audit lines are append-only")
        lines = [ln for ln in raw2.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0]),
                         json.loads(raw1.splitlines()[0]),
                         "first audit entry was rewritten")
        entries = fp.read_fleet_audit_entries(limit=5, path=self.audit_path)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["reason"], "second")
        self.assertEqual(entries[1]["reason"], "first")
        self.assertEqual(
            json.loads(self.policy_path.read_text(encoding="utf-8"))[
                "target_beta_cap"], 6)

# ---------------------------------------------------------------------------
# 3. HTTP API: caller classes, Tier-3 gates, E2E round trip, demo mode
# ---------------------------------------------------------------------------


class TestFleetSaraQuoteAndApplyHttpApi(_Phase3TestBase):
    DEN_LEAD_TID = "harness:den-lead-1"
    ALPHA_TID = "harness:alpha-1"

    def setUp(self) -> None:
        super().setUp()
        # Runtime tokens (issued Den Lead / Alpha / Beta Bearer identities).
        self.runtime_tokens_path = self.tmp / "runtime-tokens.json"
        tok_patch = mock.patch.dict(
            os.environ,
            {"WOLFEPACK_RUNTIME_TOKENS_PATH": str(self.runtime_tokens_path)})
        tok_patch.start()
        self.addCleanup(tok_patch.stop)
        self.addCleanup(_srv._reset_runtime_tokens_cache)
        _srv._reset_runtime_tokens_cache()
        self.alpha_cwd = str(self.tmp / "alpha-repo")
        self.beta_cwd = str(self.tmp / "beta-repo")
        self.sessions = [
            _session(self.ALPHA_TID, "alpha", provider_id="claude",
                     project_id="proj_alpha"),
            _session("beta-1", "beta", provider_id="antigravity",
                     project_id="proj_alpha"),
            _session("pup-b1", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4", cwd=self.alpha_cwd),
            _session("pup-o1", "pup", provider_id="openrouter", model="qwen4"),
        ]
        self.spend_guard = {
            "active_pack": {
                "id": "neon", "name": "Neon",
                "platform": "antigravity", "platform_label": "Neon",
            },
            "priority_chain": [
                _chain_entry("neon", "antigravity", active=True,
                             used_pct=31.5, burn=28.2, days_to_reset=3.88),
            ],
            "effective_low_spend": False,
        }
        self.projects_state = {
            "projects": [
                {"id": "proj_alpha", "slug": "alpha-repo", "name": "Alpha Repo",
                 "cwd": self.alpha_cwd, "lead_alpha_handle": "Wolfe",
                 "lead_thread_id": self.ALPHA_TID},
                {"id": "proj_beta", "slug": "beta-repo", "name": "Beta Repo",
                 "cwd": self.beta_cwd, "lead_thread_id": ""},
            ],
            "thread_projects": {self.ALPHA_TID: "proj_alpha"},
        }
        # Mock every read-only data adapter the shared service calls.
        self._patch_module("_list_sessions",
                           lambda: [dict(s) for s in self.sessions])
        self._patch_module("_compute_spend_guard",
                           lambda *a, **k: json.loads(json.dumps(
                               self.spend_guard)))
        self._patch_module("_is_basalt_online_for_fleet", lambda: True)
        self._patch_module("_list_beads_for_fleet", self._fake_list_beads)
        proj_patcher = mock.patch.object(
            _srv._projects, "load_projects_state",
            lambda *a, **k: json.loads(json.dumps(self.projects_state)))
        proj_patcher.start()
        self.addCleanup(proj_patcher.stop)
        den_patcher = mock.patch.object(
            _srv._projects, "load_den_lead",
            lambda *a, **k: {"thread_id": self.DEN_LEAD_TID,
                             "handle": "Wolfe"})
        den_patcher.start()
        self.addCleanup(den_patcher.stop)
        log_patcher = mock.patch.object(
            _srv.WolfeDenHandler, "log_message", lambda *a, **k: None)
        log_patcher.start()
        self.addCleanup(log_patcher.stop)
        # Force a fresh shared service per test (it binds the policy path once).
        self.addCleanup(setattr, _srv, "_FLEET_PLANNER_SERVICE", None)
        _srv._FLEET_PLANNER_SERVICE = None
        # Tokens: harness:-prefixed ids satisfy the thread-id contract.
        self.den_lead_token = _srv._issue_thread_token(
            self.DEN_LEAD_TID, tier="den_lead")
        self.alpha_token = _srv._issue_thread_token(
            self.ALPHA_TID, project_id="proj_alpha", tier="alpha")
        self.beta_token = _srv._issue_thread_token(
            "harness:beta-1", project_id="proj_beta", tier="beta")

    def _patch_module(self, name, fn):
        patcher = mock.patch.object(_srv, name, fn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fake_list_beads(self, cwd):
        if str(cwd or "") == self.alpha_cwd:
            return [{"id": "b-1", "title": "one", "status": "open"},
                    {"id": "b-2", "title": "two", "status": "open"}]
        if str(cwd or "") == self.beta_cwd:
            return [{"id": "b-3", "title": "three", "status": "open"}]
        return None

    def _start_server(self):
        httpd = _srv.WolfeDenServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
        port = httpd.server_address[1]
        t = threading.Thread(
            target=lambda: httpd.serve_forever(poll_interval=0.05), daemon=True)
        t.start()

        def stop():
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=5)

        self.addCleanup(stop)
        return f"http://127.0.0.1:{port}"

    @staticmethod
    def _req(base, method, path, body=None, headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"}
        if headers is not None:
            hdrs.update(headers)
        else:
            # headers=None models a Human/CEO browser request; agents pass explicit headers.
            hdrs[_srv.HUMAN_SESSION_HEADER] = _srv.get_human_session_token()
        req = urllib.request.Request(base + path, data=data, headers=hdrs,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = exc.read().decode("utf-8", "replace")
            try:
                return exc.code, json.loads(payload)
            except ValueError:
                return exc.code, {"raw": payload}

    def _bearer(self, token):
        return {"Authorization": "Bearer " + token}

    # -- quote access: human, Den Lead, Alpha/Beta agents -----------------------

    def test_quote_get_and_post_for_human(self):
        base = self._start_server()
        code, q = self._req(
            base, "GET",
            "/api/fleet/quote?work_size=task&bead_count=4&est_pups=8")
        self.assertEqual(code, 200)
        self.assertEqual(q["schema_version"], "fleet_quote.v1")
        self.assertIs(q["read_only"], True)
        self.assertEqual(q["actor_scope"], "human")
        self.assertRegex(q["quote_hash"], HEX64_RE)
        self.assertIn("before_vs_after", q)
        self.assertIn("sara_brief", q)
        self.assertIn("dispatch_card", q)
        code2, q2 = self._req(base, "POST", "/api/fleet/quote", {
            "work_size": "task", "bead_count": 4, "est_pups": 8,
            "proposed_policy_patch": {"target_beta_cap": 4}})
        self.assertEqual(code2, 200)
        self.assertEqual(q2["proposed_policy_patch"], {"target_beta_cap": 4})
        # Quoting is strictly read-only: nothing lands on disk.
        self.assertNoStateFiles()

    def test_quote_bad_query_params_are_400(self):
        base = self._start_server()
        for qs in ("bead_count=abc", "off_peak_eligible=maybe",
                   "ttl_seconds=xyz"):
            code, body = self._req(base, "GET", "/api/fleet/quote?" + qs)
            self.assertEqual(code, 400, qs)
        code, body = self._req(base, "POST", "/api/fleet/quote",
                               {"bogus_key": 1})
        self.assertEqual(code, 400)
        self.assertNoStateFiles()

    def test_quote_den_lead_scope_header(self):
        base = self._start_server()
        code, q = self._req(base, "GET", "/api/fleet/quote?work_size=task",
                            headers={"X-WolfeDen-Scope": "den"})
        self.assertEqual(code, 200)
        self.assertEqual(q["actor_scope"], "den")
        self.assertRegex(q["quote_hash"], HEX64_RE)
        self.assertIn("sara_brief", q)
        self.assertNoStateFiles()

    def test_quote_bearer_and_thread_id_callers(self):
        base = self._start_server()
        # Authenticated Den Lead Bearer -> scope "den".
        code, q = self._req(base, "GET", "/api/fleet/quote?work_size=task",
                            headers=self._bearer(self.den_lead_token))
        self.assertEqual(code, 200)
        self.assertEqual(q["actor_scope"], "den")
        # Alpha Bearer + Alpha thread-id header + Beta Bearer -> agent quotes.
        code, q = self._req(base, "GET", "/api/fleet/quote?work_size=task",
                            headers=self._bearer(self.alpha_token))
        self.assertEqual(code, 200)
        self.assertNotEqual(q["actor_scope"], "den")
        code, q = self._req(base, "GET", "/api/fleet/quote?work_size=task",
                            headers={"X-WolfeDen-Thread-Id": self.ALPHA_TID})
        self.assertEqual(code, 200)
        self.assertNotEqual(q["actor_scope"], "den")
        code, q = self._req(base, "GET", "/api/fleet/quote?work_size=task",
                            headers=self._bearer(self.beta_token))
        self.assertEqual(code, 200)
        self.assertNotEqual(q["actor_scope"], "den")
        self.assertNoStateFiles()

    def test_quote_invalid_bearer_is_401(self):
        base = self._start_server()
        code, body = self._req(base, "GET", "/api/fleet/quote?work_size=task",
                               headers=self._bearer("not-a-real-token"))
        self.assertEqual(code, 401)
        self.assertEqual(body.get("code"), "invalid_thread_token")
        code2, body2 = self._req(base, "POST", "/api/fleet/apply",
                                 {"confirm": True, "patch": {}},
                                 headers=self._bearer("not-a-real-token"))
        self.assertEqual(code2, 401)
        self.assertNoStateFiles()

    # -- Tier-3 apply gates: every agent/non-human caller is refused -------------

    def test_apply_403_for_every_non_human_caller(self):
        base = self._start_server()
        body = {"confirm": True, "patch": {"target_beta_cap": 5},
                "reason": "attempted escalation"}
        cases = [
            ({"X-WolfeDen-Scope": "den"}, "scope header", 401, "human_auth_required"),
            (self._bearer(self.den_lead_token), "den lead bearer", 403, "human_approval_required"),
            ({"X-WolfeDen-Thread-Id": self.ALPHA_TID}, "alpha thread id", 401, "human_auth_required"),
            (self._bearer(self.alpha_token), "alpha bearer", 403, "human_approval_required"),
            (self._bearer(self.beta_token), "beta bearer", 403, "human_approval_required"),
            ({"X-WolfeDen-Role": "sara"}, "sara role header", 401, "human_auth_required"),
            ({"X-WolfeDen-Actor": "sara"}, "sara actor header", 401, "human_auth_required"),
        ]
        for headers, label, want_status, want_code in cases:
            code, resp = self._req(base, "POST", "/api/fleet/apply",
                                   body, headers=headers)
            self.assertEqual(code, want_status, "POST " + label)
            self.assertEqual(resp.get("code"), want_code,
                             "POST " + label)
            # PATCH policy is gated the same way.
            code2, resp2 = self._req(base, "PATCH", "/api/fleet/policy",
                                     {"target_beta_cap": 5}, headers=headers)
            self.assertEqual(code2, want_status, "PATCH " + label)
            self.assertEqual(resp2.get("code"), want_code,
                             "PATCH " + label)
        # Nothing was mutated for any refused caller.
        self.assertNoStateFiles()

    def test_apply_confirmation_and_hash_errors_over_http(self):
        base = self._start_server()
        # Missing confirm.
        code, body = self._req(base, "POST", "/api/fleet/apply",
                               {"patch": {"target_beta_cap": 5}})
        self.assertEqual(code, 400)
        self.assertEqual(body.get("code"), "confirmation_required")
        # confirm: false.
        code, body = self._req(base, "POST", "/api/fleet/apply",
                               {"confirm": False,
                                "patch": {"target_beta_cap": 5}})
        self.assertEqual(code, 400)
        self.assertEqual(body.get("code"), "confirmation_required")
        # Bogus quote hash: 409 with the expected hash surfaced.
        code, body = self._req(base, "POST", "/api/fleet/apply", {
            "confirm": True, "quote_hash": "0" * 64,
            "patch": {"target_beta_cap": 5}})
        self.assertEqual(code, 409)
        self.assertEqual(body.get("code"), "stale_quote_hash")
        self.assertRegex(str(body.get("expected_quote_hash", "")), HEX64_RE)
        # Unsafe cap without the ack gate: 400.
        code, q = self._req(base, "POST", "/api/fleet/quote", {
            "work_size": "task",
            "proposed_policy_patch": {"basalt_pup_cap": 6}})
        self.assertEqual(code, 200)
        code, body = self._req(base, "POST", "/api/fleet/apply", {
            "confirm": True, "quote_hash": q["quote_hash"],
            "patch": {"basalt_pup_cap": 6}})
        self.assertEqual(code, 400)
        self.assertEqual(body.get("code"), "unsafe_basalt_cap_requires_ack")
        self.assertNoStateFiles()

    def test_apply_dry_run_over_http_writes_nothing(self):
        base = self._start_server()
        patch = {"target_beta_cap": 5, "spillover_model": "deepseek"}
        code, q = self._req(base, "POST", "/api/fleet/quote", {
            "work_size": "task", "bead_count": 3, "est_pups": 3,
            "proposed_policy_patch": patch})
        self.assertEqual(code, 200)
        code, res = self._req(base, "POST", "/api/fleet/apply", {
            "dry_run": True, "patch": patch, "quote_hash": q["quote_hash"]})
        self.assertEqual(code, 200)
        self.assertIs(res["applied"], False)
        self.assertIs(res["dry_run"], True)
        self.assertEqual(res["before"], EXPECTED_POLICY)
        self.assertEqual(res["changed_keys"],
                         ["spillover_model", "target_beta_cap"])
        self.assertEqual(res["diff"]["target_beta_cap"],
                         {"before": 3, "after": 5})
        self.assertNoStateFiles()

    def test_full_quote_apply_stale_and_audit_round_trip(self):
        base = self._start_server()
        patch1 = {"target_beta_cap": 4, "spillover_model": "deepseek"}
        code, q = self._req(base, "POST", "/api/fleet/quote", {
            "work_size": "task", "bead_count": 3, "est_pups": 3,
            "proposed_policy_patch": patch1})
        self.assertEqual(code, 200)
        hash1, qid1 = q["quote_hash"], q["quote_id"]
        # Confirmed human apply.
        code, res = self._req(base, "POST", "/api/fleet/apply", {
            "confirm": True, "quote_hash": hash1, "quote_id": qid1,
            "patch": patch1, "reason": "Scale for sprint"})
        self.assertEqual(code, 200)
        self.assertIs(res["applied"], True)
        policy = json.loads(self.policy_path.read_text(encoding="utf-8"))
        self.assertEqual(policy["target_beta_cap"], 4)
        self.assertEqual(policy["spillover_model"], "deepseek")
        self.assertTrue(self.audit_path.exists())
        # Re-submitting the SAME old hash with another patch is stale: the
        # policy fingerprint moved under it.
        code, body = self._req(base, "POST", "/api/fleet/apply", {
            "confirm": True, "quote_hash": hash1,
            "patch": {"target_beta_cap": 5}})
        self.assertEqual(code, 409)
        self.assertEqual(body.get("code"), "stale_quote_hash")
        self.assertRegex(str(body.get("expected_quote_hash", "")), HEX64_RE)
        # A fresh quote against the new policy applies cleanly.
        code, q2 = self._req(base, "POST", "/api/fleet/quote", {
            "work_size": "task",
            "proposed_policy_patch": {"target_beta_cap": 5}})
        self.assertEqual(code, 200)
        code, res2 = self._req(base, "POST", "/api/fleet/apply", {
            "confirm": True, "quote_hash": q2["quote_hash"],
            "quote_id": q2["quote_id"], "patch": {"target_beta_cap": 5},
            "reason": "second step"})
        self.assertEqual(code, 200)
        self.assertIs(res2["applied"], True)
        # Audit history comes back newest first.
        code, audit = self._req(base, "GET", "/api/fleet/audit?limit=10")
        self.assertEqual(code, 200)
        self.assertEqual(audit["count"], 2)
        entries = audit["entries"]
        self.assertEqual(entries[0]["reason"], "second step")
        self.assertEqual(entries[1]["reason"], "Scale for sprint")
        self.assertEqual(entries[0]["after"]["target_beta_cap"], 5)
        self.assertEqual(entries[1]["after"]["target_beta_cap"], 4)
        self.assertEqual(entries[0]["quote_hash"], q2["quote_hash"])
        self.assertEqual(entries[1]["quote_hash"], hash1)
        # limit validation.
        for qs in ("limit=999", "limit=abc", "limit=0", "limit=-1"):
            code, body = self._req(base, "GET", "/api/fleet/audit?" + qs)
            self.assertEqual(code, 400, qs)

    def test_demo_mode_never_touches_disk(self):
        base = self._start_server()
        with mock.patch.object(_srv, "DEMO_MODE", True):
            code, pol = self._req(base, "GET", "/api/fleet/policy")
            self.assertEqual(code, 200)
            self.assertEqual(pol["policy"], EXPECTED_POLICY)
            patch = {"target_beta_cap": 4, "spillover_model": "deepseek"}
            code, q = self._req(base, "POST", "/api/fleet/quote", {
                "work_size": "task", "proposed_policy_patch": patch})
            self.assertEqual(code, 200)
            self.assertIs(q["read_only"], True)
            code, dry = self._req(base, "POST", "/api/fleet/apply", {
                "dry_run": True, "patch": patch,
                "quote_hash": q["quote_hash"]})
            self.assertEqual(code, 200)
            self.assertIs(dry["applied"], False)
            self.assertIs(dry["demo_mode"], True)
            code, res = self._req(base, "POST", "/api/fleet/apply", {
                "confirm": True, "quote_hash": q["quote_hash"],
                "quote_id": q["quote_id"], "patch": patch,
                "reason": "demo scale-up"})
            self.assertEqual(code, 200)
            self.assertIs(res["applied"], True)
            self.assertIs(res["demo_mode"], True)
            code, pol2 = self._req(base, "GET", "/api/fleet/policy")
            self.assertEqual(code, 200)
            self.assertEqual(pol2["policy"]["target_beta_cap"], 4)
            self.assertEqual(pol2["policy"]["spillover_model"], "deepseek")
            code, audit = self._req(base, "GET", "/api/fleet/audit?limit=10")
            self.assertEqual(code, 200)
            self.assertIs(audit["demo_mode"], True)
            self.assertEqual(audit["count"], 1)
            self.assertEqual(audit["entries"][0]["reason"], "demo scale-up")
        # Both state files stay non-existent on disk after demo mode.
        self.assertFalse(self.policy_path.exists())
        self.assertFalse(self.audit_path.exists())

# ---------------------------------------------------------------------------
# 4. Phase 3 UI: static checks + Node.js controller verification
# ---------------------------------------------------------------------------

# Same fence markers the Phase 2 suite uses; the Phase 3 helpers live inside
# the helpers slice and the Phase 3 wiring inside the wiring slice.
MARKER_HELPERS = "// --- Fleet Capacity Phase 2 UI helpers (wp-4yc.3) ---"
MARKER_HELPERS_END = "// --- End Fleet Capacity Phase 2 UI helpers (wp-4yc.3) ---"
MARKER_WIRING = "// --- Browser wiring for Fleet Capacity Phase 2 UI (wp-4yc.3) ---"
MARKER_WIRING_END = "// --- End Browser wiring for Fleet Capacity Phase 2 UI (wp-4yc.3) ---"

PHASE3_NAMES = [
    "computeFleetPolicyPatchFromForm",
    "renderFleetApplyConfirmHtml",
    "renderFleetAuditHistoryHtml",
]

PHASE3_CSS_CLASSES = [
    ".fleet-apply-bar",
    ".fleet-apply-confirm-panel",
    ".fleet-apply-diff-table",
    ".fleet-apply-diff-row",
    ".fleet-apply-unsafe-box",
    ".fleet-apply-reason-input",
    ".fleet-apply-success-box",
    ".fleet-audit-list",
    ".fleet-audit-row",
]

_LIGHT_SELECTORS = (':root[data-theme="light"]', "body.theme-light",
                    "body.light")


def _extract_inline_js(html: str) -> str:
    return "\n;\n".join(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S))


# -- Python-side UI fixtures (mirrors of the backend response shapes) ---------

P3_SNAPSHOT = {
    "ok": True,
    "pace": {"active_pack_id": "neon", "packs": []},
    "seats": {"active_total": 3, "active_betas": 3, "active_pups": 0,
              "active_alphas": 1},
    "quota": {"pack_id": "neon", "pack_name": "Neon", "pace_status": "tight"},
    "backlog": {"open": 4, "in_progress": 0},
    "workers": {"basalt_online": True, "basalt_slot_cap": 4},
    "projects": [],
}
P3_POLICY = {"ok": True, "policy": dict(EXPECTED_POLICY)}
P3_SIM = {
    "ok": True, "read_only": True, "summary": "sim ok",
    "recommended_settings": {"basalt_cap": 4, "beta_count": 3,
                             "spillover_model": "qwen4"},
}
P3_QUOTE = {
    "ok": True, "read_only": True, "schema_version": "fleet_quote.v1",
    "quote_id": "fq_" + "a1" * 8,
    "quote_hash": "b2" * 32,
    "policy_fingerprint": "c3" * 8,
    "work_size": "task", "bead_count": 4, "est_pups": 8,
    "recommended_action": "dispatch", "rationale": "Dispatch now.",
    "projected_eta_hours": 0.5, "projected_cost_usd": 0.024,
    "before_vs_after": {"changed_keys": []},
    "warnings": [],
    "guardrails": {"requires_human_confirmation": True, "tier3_flags": [],
                   "triggered": []},
    "sara_brief": {"headline": "Fleet quote", "markdown": "brief"},
    "dispatch_card": {"title": "Fleet quote", "read_only": True,
                      "metrics": [], "warnings": [], "apply_hint": ""},
    "guardrails_triggered": [],
}
P3_AUDIT_ENTRIES = [
    {"timestamp": "2026-12-20T10:00:00Z", "actor": "human",
     "quote_hash": "d4" * 32, "reason": "Scale for sprint",
     "changed_keys": ["target_beta_cap"],
     "diff": {"target_beta_cap": {"before": 3, "after": 4}},
     "demo_mode": False},
]
P3_AUDIT = {"ok": True, "entries": P3_AUDIT_ENTRIES, "count": 1,
            "demo_mode": False}
P3_APPLY_SUCCESS = {
    "ok": True, "applied": True, "dry_run": False, "demo_mode": False,
    "policy": dict(EXPECTED_POLICY, target_beta_cap=4),
    "changed_keys": ["target_beta_cap"],
    "diff": {"target_beta_cap": {"before": 3, "after": 4}},
    "audit_entry": {"audit_id": "fa_abc123def456"},
}
P3_RESP = {
    "/api/fleet/snapshot": P3_SNAPSHOT,
    "/api/fleet/pace": P3_SNAPSHOT["pace"],
    "/api/fleet/policy": P3_POLICY,
    "/api/fleet/simulate": P3_SIM,
    "/api/fleet/quote": P3_QUOTE,
    "/api/fleet/audit": P3_AUDIT,
    "/api/fleet/apply": P3_APPLY_SUCCESS,
}


def _p3_mocks() -> str:
    """JS preamble: fixtures + the shared mocked-fetch controller harness."""
    def enc(obj):
        return json.dumps(obj, ensure_ascii=False)

    fixtures = "\n".join(
        "const %s = %s;" % (name, enc(value))
        for name, value in (
            ("P3_SNAPSHOT", P3_SNAPSHOT),
            ("P3_POLICY", P3_POLICY),
            ("P3_SIM", P3_SIM),
            ("P3_QUOTE", P3_QUOTE),
            ("P3_AUDIT", P3_AUDIT),
            ("P3_APPLY_SUCCESS", P3_APPLY_SUCCESS),
            ("P3_RESP", P3_RESP),
        )
    )
    harness = r'''
// wp-06a.13: page-level impact-confirmation alias. confirmApplyPolicy now
// gates through _icAsk before applying. The stub auto-confirms, but mirrors
// the real module's single-instance guard: while one dialog is open, a second
// ask resolves false — that is what stops a synchronous double-click from
// double-POSTing. The modal itself (cancel = no mutation, type-to-confirm,
// Escape/focus) is covered by tests/test_impact_confirm_ui.py.
let _icAskOpen = false;
const _icAsk = function () {
  if (_icAskOpen) return Promise.resolve(false);
  _icAskOpen = true;
  return Promise.resolve(true).then(function (v) { _icAskOpen = false; return v; });
};
function p3Harness(opts) {
  opts = opts || {};
  const calls = [];
  const responses = opts.responses || P3_RESP;
  let pending = [];
  const fetchImpl = function (url, init) {
    const rec = {url: url, init: init || {}};
    calls.push(rec);
    if (opts.impl) {
      const r = opts.impl(url, init, calls.length);
      if (r) return r;
    }
    const body = responses[url.split("?")[0]];
    if (body === undefined) {
      return Promise.resolve({ok: false, status: 404,
        json: function () { return Promise.resolve({}); }});
    }
    return Promise.resolve({ok: true,
      json: function () { return Promise.resolve(body); }});
  };
  const ctrl = createFleetWhatIfController({
    fetchImpl: fetchImpl,
    scheduleTimer: function (fn, ms) {
      const t = {fn: fn, ms: ms, cleared: false};
      pending.push(t);
      return t;
    },
    clearTimer: function (t) { if (t) t.cleared = true; },
    debounceMs: 180,
    onStateChange: opts.onStateChange,
    onApplied: opts.onApplied,
  });
  return {
    ctrl: ctrl, calls: calls, pending: pending,
    flushDebounce: function () {
      const due = pending.filter(function (t) { return !t.cleared; });
      pending = [];
      due.forEach(function (t) { t.fn(); });
      return due.length;
    },
  };
}
function p3Settle(n) {
  let p = Promise.resolve();
  for (let i = 0; i < (n || 4); i++) {
    p = p.then(function () {
      return new Promise(function (r) { setImmediate(r); });
    });
  }
  return p;
}
function p3Body(rec) { return JSON.parse(rec.init.body); }
function p3Posts(calls, path) {
  return calls.filter(function (c) {
    return c.url.indexOf(path) === 0 && (c.init.method || "GET") === "POST";
  });
}
function p3LivePolicy(st) {
  return (st.policy && st.policy.policy && typeof st.policy.policy === "object")
    ? st.policy.policy : st.policy;
}
'''
    return fixtures + "\n" + harness


_JS_APPLY_FLOW = r'''
const assert = require("assert");
(async function () {
  const h = p3Harness({});
  await h.ctrl.openDrawer({source: "manual"});
  const st = h.ctrl.getState();
  // (1) Opening the drawer preloads the audit list; confirm stays closed.
  assert.ok(h.calls.some(function (c) {
    return c.url === "/api/fleet/audit?limit=8"
      && (c.init.method || "GET") === "GET";
  }), "audit preload missing: "
    + h.calls.map(function (c) { return c.url; }).join());
  assert.deepStrictEqual(st.auditEntries, P3_AUDIT.entries);
  assert.strictEqual(st.applyUi.confirmOpen, false);
  // No diff vs live policy -> the Apply button is disabled.
  const htmlNoDiff = renderFleetApplyConfirmHtml(
    st.applyUi, st.quote, st.policy, st.form);
  assert.ok(htmlNoDiff.includes('id="fleetApplyStartBtn"'));
  assert.ok(/id="fleetApplyStartBtn"[^>]*disabled/.test(htmlNoDiff),
    "start button must be disabled with no diff");
  assert.ok(htmlNoDiff.includes("No policy changes vs live"));
  // (2) Form change -> the quote carries the proposed patch, diff rows appear.
  h.calls.length = 0;
  h.ctrl.updateForm({beta_count: 4, spillover_model: "deepseek"});
  h.flushDebounce();
  await p3Settle();
  const st2 = h.ctrl.getState();
  const quotePosts = p3Posts(h.calls, "/api/fleet/quote");
  assert.strictEqual(quotePosts.length, 1);
  const qbody = p3Body(quotePosts[0]);
  assert.deepStrictEqual(qbody.proposed_policy_patch,
    {spillover_model: "deepseek", target_beta_cap: 4});
  const diffInfo = computeFleetPolicyPatchFromForm(st2.form, p3LivePolicy(st2));
  assert.deepStrictEqual(diffInfo.changedKeys,
    ["spillover_model", "target_beta_cap"]);
  assert.deepStrictEqual(diffInfo.diffRows, [
    {key: "spillover_model", before: "helium", after: "deepseek"},
    {key: "target_beta_cap", before: 3, after: 4},
  ]);
  // The confirm panel opens as a PURE state change: zero network calls.
  h.calls.length = 0;
  h.ctrl.openApplyConfirm();
  assert.strictEqual(h.calls.length, 0,
    "openApplyConfirm must not hit the network");
  assert.strictEqual(h.ctrl.getState().applyUi.confirmOpen, true);
  const htmlConfirm = renderFleetApplyConfirmHtml(
    st2.applyUi, st2.quote, st2.policy, st2.form);
  assert.ok(htmlConfirm.includes('id="fleetApplyConfirmPanel"'));
  assert.ok(htmlConfirm.includes("Tier-3 Human Confirmation"));
  assert.ok(htmlConfirm.includes(P3_QUOTE.quote_hash.slice(0, 12)),
    "quote hash pill missing");
  assert.ok(htmlConfirm.includes("target_beta_cap"));
  assert.ok(htmlConfirm.includes("spillover_model"));
  assert.ok(htmlConfirm.includes('id="fleetApplyReasonInput"'));
  assert.ok(!htmlConfirm.includes("fleet-apply-unsafe-box"),
    "no unsafe box for a safe patch");
  assert.ok(!/id="fleetApplyConfirmBtn"[^>]*disabled/.test(htmlConfirm),
    "confirm button enabled once a diff is staged");
  console.log("FLEET_P3_FLOW_OK");
})().catch(function (e) { console.error((e && e.stack) || e); process.exit(1); });
'''

_JS_APPLY_UNSAFE = r'''
const assert = require("assert");
(async function () {
  const h = p3Harness({});
  await h.ctrl.openDrawer({source: "manual"});
  // (4) basalt_cap 6 -> unsafe ack required, confirm refused without it.
  h.ctrl.updateForm({basalt_cap: 6});
  h.flushDebounce();
  await p3Settle();
  const st = h.ctrl.getState();
  const diffInfo = computeFleetPolicyPatchFromForm(st.form, p3LivePolicy(st));
  assert.strictEqual(diffInfo.requiresUnsafeBasaltAck, true);
  assert.strictEqual(diffInfo.patch.basalt_pup_cap, 6);
  h.ctrl.openApplyConfirm();
  const html = renderFleetApplyConfirmHtml(
    st.applyUi, st.quote, st.policy, st.form);
  assert.ok(html.includes("fleet-apply-unsafe-box"),
    "amber unsafe box rendered");
  assert.ok(html.includes("primary local compute KV thrash"),
    "KV thrash warning text missing");
  assert.ok(html.includes('id="fleetApplyUnsafeAck"'));
  assert.ok(/id="fleetApplyConfirmBtn"[^>]*disabled/.test(html),
    "confirm disabled without the ack");
  const before = h.calls.length;
  const res = await h.ctrl.confirmApplyPolicy();
  assert.strictEqual(res.ok, false);
  assert.ok(/acknowledge/i.test(res.error || ""),
    "refusal mentions the ack: " + res.error);
  assert.strictEqual(h.calls.length, before,
    "zero POST /api/fleet/apply without the ack");
  // With the ack checked, the POST carries the gate + the quote binding.
  h.ctrl.setApplyUnsafeAck(true);
  assert.strictEqual(h.ctrl.getState().applyUi.unsafeAck, true);
  h.calls.length = 0;
  const res2 = await h.ctrl.confirmApplyPolicy();
  const posts = p3Posts(h.calls, "/api/fleet/apply");
  assert.strictEqual(posts.length, 1);
  const body = p3Body(posts[0]);
  assert.strictEqual(body.confirm, true);
  assert.strictEqual(body.allow_unsafe_basalt_cap, true);
  assert.strictEqual(body.quote_hash, P3_QUOTE.quote_hash);
  assert.strictEqual(body.quote_id, P3_QUOTE.quote_id);
  assert.deepStrictEqual(body.patch, {basalt_pup_cap: 6});
  assert.strictEqual(res2.ok, true);
  assert.strictEqual(res2.applied, true);
  console.log("FLEET_P3_UNSAFE_OK");
})().catch(function (e) { console.error((e && e.stack) || e); process.exit(1); });
'''

_JS_APPLY_DOUBLE_CLICK = r'''
const assert = require("assert");
(async function () {
  let applyResolver = null;
  const h = p3Harness({
    impl: function (url) {
      if (url.indexOf("/api/fleet/apply") === 0) {
        return new Promise(function (res) { applyResolver = res; });
      }
      return null;
    },
  });
  await h.ctrl.openDrawer({source: "manual"});
  h.ctrl.updateForm({beta_count: 4});
  h.flushDebounce();
  await p3Settle();
  h.ctrl.openApplyConfirm();
  // (5) Double-click guard: exactly ONE POST goes out, the second call is
  // refused synchronously while the first is still in flight.
  const p1 = h.ctrl.confirmApplyPolicy();
  const p2 = h.ctrl.confirmApplyPolicy();
  await p3Settle(2);
  const posts = p3Posts(h.calls, "/api/fleet/apply");
  assert.strictEqual(posts.length, 1,
    "double-click must not double-POST, got " + posts.length);
  const r2 = await p2;
  assert.strictEqual(r2.ok, false);
  assert.ok(/in flight/i.test(r2.error || ""),
    "second click refused: " + r2.error);
  // Release the in-flight apply and let the success path finish.
  if (applyResolver) {
    applyResolver({ok: true,
      json: function () { return Promise.resolve(P3_APPLY_SUCCESS); }});
  }
  const r1 = await p1;
  assert.strictEqual(r1.ok, true);
  assert.strictEqual(r1.applied, true);
  console.log("FLEET_P3_DOUBLE_CLICK_OK");
})().catch(function (e) { console.error((e && e.stack) || e); process.exit(1); });
'''

_JS_APPLY_STALE = r'''
const assert = require("assert");
(async function () {
  const h = p3Harness({
    impl: function (url) {
      if (url.indexOf("/api/fleet/apply") === 0) {
        return Promise.resolve({
          ok: false, status: 409,
          json: function () { return Promise.resolve({
            ok: false, applied: false,
            error: "Quote hash is stale: the live policy drifted since "
              + "the quote was taken.",
            code: "stale_quote_hash",
            expected_quote_hash: "e5" + "f6".repeat(31),
          }); },
        });
      }
      return null;
    },
  });
  await h.ctrl.openDrawer({source: "manual"});
  const policyBefore = JSON.parse(
    JSON.stringify(h.ctrl.getState().policy === undefined ? null
      : h.ctrl.getState().policy));
  h.ctrl.updateForm({beta_count: 4});
  h.flushDebounce();
  await p3Settle();
  h.ctrl.openApplyConfirm();
  // (6) Stale 409 -> inline error + Refresh Quote action, no policy mutation.
  const res = await h.ctrl.confirmApplyPolicy();
  assert.strictEqual(res.ok, false);
  const st = h.ctrl.getState();
  assert.strictEqual(st.applyUi.errorCode, "stale_quote_hash");
  assert.ok(st.applyUi.error && st.applyUi.error.length > 0,
    "inline error text missing");
  assert.strictEqual(st.applyUi.busy, false,
    "busy flag must reset after a failure");
  assert.deepStrictEqual(
    st.policy === undefined ? null : st.policy, policyBefore,
    "st.policy must not mutate on a stale-hash failure");
  const html = renderFleetApplyConfirmHtml(
    st.applyUi, st.quote, st.policy, st.form);
  assert.ok(html.includes('id="fleetApplyErrorBox"'), "error box rendered");
  assert.ok(html.includes('data-fleet-apply-action="refresh-quote"'),
    "refresh action offered for stale hash");
  assert.ok(html.includes("Refresh Quote"));
  assert.ok(!/id="fleetApplyConfirmBtn"[^>]*disabled/.test(html),
    "confirm re-enabled after the failure");
  console.log("FLEET_P3_STALE_OK");
})().catch(function (e) { console.error((e && e.stack) || e); process.exit(1); });
'''

_JS_APPLY_SUCCESS = r'''
const assert = require("assert");
(async function () {
  let appliedCallbacks = 0;
  let lastApplied = null;
  const h = p3Harness({
    onApplied: function (r) { appliedCallbacks++; lastApplied = r; },
  });
  await h.ctrl.openDrawer({source: "manual"});
  h.ctrl.updateForm({beta_count: 4});
  h.flushDebounce();
  await p3Settle();
  h.ctrl.openApplyConfirm();
  h.ctrl.setApplyReason("Scale for sprint");
  h.calls.length = 0;
  // (7) Success: st.policy updates, panel closes, audit/sim/quote refresh.
  const res = await h.ctrl.confirmApplyPolicy();
  assert.strictEqual(res.ok, true);
  assert.strictEqual(res.applied, true);
  const st = h.ctrl.getState();
  assert.deepStrictEqual(st.policy, P3_APPLY_SUCCESS.policy);
  assert.strictEqual(st.applyUi.confirmOpen, false);
  assert.strictEqual(st.applyUi.unsafeAck, false);
  assert.strictEqual(st.applyUi.reason, "");
  assert.strictEqual(st.applyUi.busy, false);
  assert.ok(st.applyUi.lastResult && st.applyUi.lastResult.applied === true,
    "lastResult captured");
  assert.strictEqual(appliedCallbacks, 1);
  assert.strictEqual(lastApplied, res);
  // The POST carried confirm + reason + the quote binding.
  const posts = p3Posts(h.calls, "/api/fleet/apply");
  assert.strictEqual(posts.length, 1);
  const body = p3Body(posts[0]);
  assert.strictEqual(body.confirm, true);
  assert.strictEqual(body.reason, "Scale for sprint");
  assert.strictEqual(body.quote_hash, P3_QUOTE.quote_hash);
  assert.strictEqual(body.quote_id, P3_QUOTE.quote_id);
  assert.strictEqual(body.allow_unsafe_basalt_cap, undefined);
  // Post-apply refresh chain: audit, simulate and quote all ran again.
  assert.ok(h.calls.some(function (c) {
    return c.url === "/api/fleet/audit?limit=8"
      && (c.init.method || "GET") === "GET";
  }), "audit refreshed after apply");
  assert.ok(p3Posts(h.calls, "/api/fleet/simulate").length >= 1,
    "simulate refreshed after apply");
  assert.ok(p3Posts(h.calls, "/api/fleet/quote").length >= 1,
    "quote refreshed after apply");
  const successHtml = renderFleetApplyConfirmHtml(
    st.applyUi, st.quote, st.policy, st.form);
  assert.ok(successHtml.includes('id="fleetApplySuccessBox"'));
  assert.ok(successHtml.includes("fa_abc123def456"), "audit id pill");
  assert.ok(successHtml.includes("Applied 1 policy change(s)"),
    "success summary text");
  assert.ok(successHtml.includes("target_beta_cap"));
  // Audit history renderer shows the preloaded entry.
  const auditHtml = renderFleetAuditHistoryHtml(st.auditEntries);
  assert.ok(auditHtml.includes("Recent Apply Audit (1)"));
  assert.ok(auditHtml.includes("Scale for sprint"));
  assert.ok(auditHtml.includes("2026-12-20T10:00:00Z"));
  console.log("FLEET_P3_SUCCESS_OK");
})().catch(function (e) { console.error((e && e.stack) || e); process.exit(1); });
'''

_JS_XSS = r'''
const assert = require("assert");
const HOSTILES = [
  '<script>alert(1)</script>',
  '<img src=x onerror=alert(1)>',
  '" onmouseover="alert(1)',
  "'> <svg/onload=alert(1)>",
];
const ALLOWED_TAGS = ["div", "button", "input", "span", "summary",
  "details", "label"];
function assertClean(html, label) {
  assert.ok(!/<script/i.test(html), label + ": raw <script leaked");
  assert.ok(!/\[object Object\]/.test(html),
    label + ": [object Object] leaked");
  // Every raw "<" must open one of the renderers' own whitelisted tags:
  // anything else means a hostile payload escaped the esc() filter.
  const rx = /<\s*([a-zA-Z!/?])/g;
  let m;
  while ((m = rx.exec(html)) !== null) {
    const rest = html.slice(m.index + m[0].length);
    let name = (m[1] + (rest.match(/^[a-zA-Z0-9-]*/) || [""])[0])
      .toLowerCase();
    // Closing tags (</button>, </div>) share the openers' whitelist.
    if (name.charAt(0) === "/") name = name.slice(1);
    assert.ok(ALLOWED_TAGS.indexOf(name) >= 0,
      label + ": unexpected raw tag <" + name + ">");
  }
}
function escRef(s) {
  return String(s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
// (8) XSS escaping of reason/actor/quote_id/diff values in both renderers.
for (const hz of HOSTILES) {
  const ui = {
    confirmOpen: true, unsafeAck: true, reason: hz, busy: false,
    error: hz, errorCode: "stale_quote_hash",
    lastResult: {applied: true, changed_keys: [hz],
      audit_entry: {audit_id: hz}, demo_mode: false},
  };
  const quote = {quote_hash: hz, quote_id: hz};
  const policyResp = {policy: {basalt_pup_cap: 4,
    allow_openrouter_spillover: true, spillover_model: "qwen4",
    target_beta_cap: 3}};
  // A hostile spillover_model in the FORM lands in a diff row value.
  const form = {basalt_cap: 6, allow_openrouter_spillover: true,
    spillover_model: hz, beta_count: 5};
  const html = renderFleetApplyConfirmHtml(ui, quote, policyResp, form);
  assertClean(html, "confirm:" + hz);
  assert.ok(html.includes(escRef(hz)), "escaped reason not present");
  const entries = [{
    timestamp: hz, actor: hz, quote_hash: hz, reason: hz,
    changed_keys: [hz], diff: {k: {before: hz, after: hz}},
    demo_mode: true,
  }];
  const html2 = renderFleetAuditHistoryHtml(entries);
  assertClean(html2, "audit:" + hz);
  assert.ok(html2.includes(escRef(hz)), "escaped audit reason not present");
}
// Benign sanity: empty audit state and a plain entry render normally.
assert.ok(renderFleetAuditHistoryHtml([])
  .includes("No policy applies recorded yet."));
const plain = renderFleetAuditHistoryHtml([{
  timestamp: "2026-12-20T10:00:00Z", actor: "human", quote_hash: "ab",
  reason: "Scale for sprint", changed_keys: ["target_beta_cap"],
  diff: {target_beta_cap: {before: 3, after: 4}}, demo_mode: false,
}]);
assertClean(plain, "plain");
assert.ok(plain.includes("3 → 4"), "diff pair rendered");
console.log("FLEET_P3_XSS_OK");
'''


class TestFleetApplyUiAndController(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = INDEX_HTML.read_bytes()
        cls.html = cls.raw.decode("utf-8")
        esc_start = cls.html.index("function esc(str) {")
        esc_end = cls.html.index("const ANSI_ESCAPE_RE", esc_start)
        cls.esc_src = cls.html[esc_start:esc_end]
        assert "function esc(str) {" in cls.esc_src
        h0 = cls.html.index(MARKER_HELPERS)
        h1 = cls.html.index(MARKER_HELPERS_END)
        cls.helpers_src = cls.html[h0:h1]
        for name in PHASE3_NAMES + ["createFleetWhatIfController"]:
            if ("function " + name + "(") not in cls.helpers_src:
                raise AssertionError("helper slice is missing " + name)
        w0 = cls.html.index(MARKER_WIRING)
        w1 = cls.html.index(MARKER_WIRING_END)
        cls.wiring_src = cls.html[w0:w1]
        cls.helper_block = "\n".join((cls.esc_src, cls.helpers_src,
                                      _p3_mocks()))

    # -- file hygiene & syntax ---------------------------------------------------

    def test_file_hygiene(self) -> None:
        self.assertFalse(self.raw.startswith(b"\xef\xbb\xbf"),
                         "index.html must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", self.raw, "index.html must use LF endings")
        own = pathlib.Path(__file__).read_bytes()
        self.assertFalse(own.startswith(b"\xef\xbb\xbf"),
                         "this test file must not have a UTF-8 BOM")
        self.assertNotIn(b"\r\n", own, "this test file must use LF endings")

    def test_node_check_all_inline_scripts(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        joined = _extract_inline_js(self.html)
        self.assertTrue(joined.strip(),
                        "no inline <script> blocks found in index.html")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            js_path = pathlib.Path(tmpdir) / "index_inline_wp_4yc4.js"
            js_path.write_text(joined, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, "--check", str(js_path)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=120,
            )
        self.assertEqual(proc.returncode, 0,
                         "node --check failed:\n" + proc.stderr)
        self.assertEqual(proc.stderr.strip(), "",
                         "node --check stderr not empty")

    # -- Phase 3 static surface ----------------------------------------------------

    def test_phase3_exports(self) -> None:
        export_idx = self.html.index("window._wolfedenFleetUiHelpers")
        export_block = self.html[export_idx:export_idx + 3000]
        for name in PHASE3_NAMES:
            self.assertIn(name, export_block, name + " not exported")
            self.assertIn("function " + name + "(", self.helpers_src,
                          name + " not defined in the helper slice")

    def test_read_only_banner(self) -> None:
        self.assertIn('id="fleetWhatIfReadOnlyBanner"', self.html)
        banner_at = self.html.index('id="fleetWhatIfReadOnlyBanner"')
        snippet = self.html[banner_at:banner_at + 400].lower()
        self.assertIn("wp-4yc.4", snippet)
        self.assertIn("human confirmation", snippet)

    def test_phase3_css_and_light_theme_parity(self) -> None:
        for selector in _LIGHT_SELECTORS:
            self.assertIn(selector, self.html,
                          "light-theme selector missing: " + selector)
        for css in PHASE3_CSS_CLASSES:
            # Base block + light-theme parity block (grouped selectors).
            self.assertGreaterEqual(
                self.html.count(css), 2,
                css + " lacks a light-theme parity rule")

    def test_wiring_hooks(self) -> None:
        for hook in ('data-fleet-apply-action="open"',
                     'data-fleet-apply-action="confirm"',
                     'data-fleet-apply-action="cancel"',
                     'data-fleet-apply-action="refresh-quote"',
                     'data-fleet-apply-unsafe-ack="1"',
                     'data-fleet-apply-reason="1"',
                     'id="fleetApplyStartBtn"',
                     'id="fleetApplyConfirmBtn"',
                     'id="fleetApplyCancelBtn"',
                     'id="fleetApplyUnsafeAck"',
                     'id="fleetApplyReasonInput"'):
            self.assertIn(hook, self.html, hook + " missing")
        for name in ("openApplyConfirm", "cancelApplyConfirm",
                     "confirmApplyPolicy", "setApplyUnsafeAck",
                     "setApplyReason", "onApplied"):
            self.assertIn(name, self.wiring_src,
                          name + " missing from the wiring slice")
        # The Pass 2 renderer calls both Phase 3 renderers.
        self.assertIn("renderFleetApplyConfirmHtml(applyUi", self.helpers_src)
        self.assertIn("renderFleetAuditHistoryHtml(auditEntries",
                      self.helpers_src)

    # -- Node.js controller runners -------------------------------------------------

    def _run_js(self, js_block: str, ok_marker: str, runner_name: str) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available on PATH")
        harness = self.helper_block + "\n" + js_block
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            runner = pathlib.Path(tmpdir) / runner_name
            runner.write_text(harness, encoding="utf-8", newline="\n")
            proc = subprocess.run(
                [node, str(runner)],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=90,
            )
        self.assertEqual(
            proc.returncode, 0,
            "JS Phase 3 test failed:\nstdout:\n%s\nstderr:\n%s"
            % (proc.stdout, proc.stderr))
        self.assertIn(ok_marker, proc.stdout)

    def test_apply_flow_preload_diff_and_confirm_open(self) -> None:
        self._run_js(_JS_APPLY_FLOW, "FLEET_P3_FLOW_OK",
                     "run_fleet_p3_flow.js")

    def test_unsafe_cap_ack_gate(self) -> None:
        self._run_js(_JS_APPLY_UNSAFE, "FLEET_P3_UNSAFE_OK",
                     "run_fleet_p3_unsafe.js")

    def test_double_click_guard(self) -> None:
        self._run_js(_JS_APPLY_DOUBLE_CLICK, "FLEET_P3_DOUBLE_CLICK_OK",
                     "run_fleet_p3_double_click.js")

    def test_stale_hash_inline_error_and_refresh_action(self) -> None:
        self._run_js(_JS_APPLY_STALE, "FLEET_P3_STALE_OK",
                     "run_fleet_p3_stale.js")

    def test_success_updates_policy_and_refresh_chain(self) -> None:
        self._run_js(_JS_APPLY_SUCCESS, "FLEET_P3_SUCCESS_OK",
                     "run_fleet_p3_success.js")

    def test_xss_escaping_in_phase3_renderers(self) -> None:
        self._run_js(_JS_XSS, "FLEET_P3_XSS_OK", "run_fleet_p3_xss.js")


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)