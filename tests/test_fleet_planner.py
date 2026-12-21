"""Hermetic tests for the Fleet Capacity & Two-Pass What-If Playground (wp-4yc.2).

Covers, per the Pup brief, seven areas:

1. ``TestFleetPolicyAndIsolation`` -- sandboxed policy path, env override,
   default policy values, atomic persistence, the unsafe-Basalt-cap gate and
   strict validation / corrupt-file degradation.
2. ``TestWorkerSplitAndSpillover`` -- Basalt-first placement, OpenRouter
   spillover, queueing when spillover is off, KV-thrash and offline warnings.
3. ``TestFleetPaceMath`` -- the canonical Neon runway example, tight and
   sustainable pace, exhausted primary with healthy failover, uncapped packs.
4. ``TestLiveFleetSnapshot`` -- session filtering, seat/worker counts and
   labels, per-project bead aggregation, project filtering, purity.
5. ``TestTwoPassWhatIfSimulation`` -- Pass 1 capacity math, Pass 2 quota
   runway, zero-backlog / zero-Beta stalls, KV-thrash penalty, failover,
   zero-discount parity (the legacy ``off_peak`` toggle is validated then
   ignored, wp-e3l.27), strict input validation.
6. ``TestStatelessFleetQuote`` -- determinism, dispatch / queue recommendation
   and every guardrail code.
7. ``TestFleetHttpApiIntegration`` -- all five ``/api/fleet/*`` routes against
   a real ``WolfeDenServer`` on an ephemeral port with mocked read-only
   adapters, including DEMO_MODE behaviour.

Every test installs ``tests._isolation.install_test_sandbox()`` (done at import
below), then works inside its own ``tempfile.mkdtemp`` root that is removed in
cleanup. No live home state is read or mutated; the only network traffic is
the throwaway localhost HTTP server on an ephemeral port.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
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
    "spillover_model": "helium",
    "spillover_chain": ["helium", "qwen4", "deepseek", "glm"],
    "target_beta_cap": 3,
    "max_total_seats": 15,
    "max_pups_per_beta": 2,
    "tight_headroom_ratio": 1.15,
}


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _session(sid, role, *, status="running", **extra):
    """A session row; ``status='running'`` + no terminal evidence == active."""
    row = {"id": sid, "status": status, "role": role}
    row.update(extra)
    return row


def _agy_betas(count, prefix="beta"):
    """``count`` running Antigravity-platform Beta rows (observed Beta count)."""
    return [
        _session(f"{prefix}-{i}", "beta", provider_id="antigravity")
        for i in range(1, count + 1)
    ]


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


def _neon_guard():
    """The canonical overshooting Neon (antigravity) spend guard."""
    return {
        "active_pack": {
            "id": "neon",
            "name": "Neon",
            "platform": "antigravity",
            "platform_label": "Neon",
        },
        "priority_chain": [
            _chain_entry(
                "neon", "antigravity", active=True,
                used_pct=31.5, burn=28.2, days_to_reset=3.88,
            ),
        ],
        "effective_low_spend": False,
    }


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


def _pack(pace, pack_id):
    return next(p for p in pace["packs"] if p["pack_id"] == pack_id)


def _codes(rows):
    return [str(r.get("code")) for r in rows or []]


class _FleetTestBase(unittest.TestCase):
    """Common sandbox + temp-dir plumbing."""

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="wolfepack-fleet-test-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), ignore_errors=True)
        # The sandbox already moved DEFAULT_FLEET_POLICY_PATH off live home;
        # per-test writes additionally go through this explicit override.
        self.policy_path = self.tmp / "fleet-policy.json"
        patcher = mock.patch.dict(
            os.environ, {"WOLFEPACK_FLEET_POLICY_FILE": str(self.policy_path)}
        )
        patcher.start()
        self.addCleanup(patcher.stop)


# ---------------------------------------------------------------------------
# 1. Policy path, defaults, persistence and validation
# ---------------------------------------------------------------------------


class TestFleetPolicyAndIsolation(_FleetTestBase):
    def test_sandbox_redirects_default_policy_path_out_of_live_home(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("WOLFEPACK_FLEET_POLICY_FILE", None)
            path = fp.default_fleet_policy_path()
        self.assertEqual(path, fp.DEFAULT_FLEET_POLICY_PATH)
        self.assertFalse(is_under_live_home_state(path))
        root = get_sandbox_root()
        self.assertIsNotNone(root)
        resolved = path.resolve()
        self.assertTrue(resolved == root or root in resolved.parents)

    def test_env_override_moves_policy_path(self):
        custom = self.tmp / "custom-policy.json"
        with mock.patch.dict(os.environ, {"WOLFEPACK_FLEET_POLICY_FILE": str(custom)}):
            self.assertEqual(fp.default_fleet_policy_path(), custom)
            res = fp.update_fleet_policy({"target_beta_cap": 4})
            self.assertTrue(res["ok"])
            self.assertTrue(custom.exists())
            self.assertEqual(fp.get_fleet_policy()["target_beta_cap"], 4)

    def test_default_policy_values(self):
        self.assertEqual(fp.DEFAULT_FLEET_POLICY, EXPECTED_POLICY)
        pol = fp.get_fleet_policy(self.tmp / "missing.json")
        self.assertEqual(pol["basalt_pup_cap"], 4)
        self.assertIs(pol["allow_openrouter_spillover"], True)
        self.assertEqual(pol["spillover_model"], "helium")
        self.assertEqual(pol["spillover_chain"], ["helium", "qwen4", "deepseek", "glm"])
        self.assertEqual(pol["target_beta_cap"], 3)
        self.assertEqual(pol["max_total_seats"], 15)

    def test_update_persists_atomically_and_reads_back(self):
        res = fp.update_fleet_policy({"target_beta_cap": 5}, self.policy_path)
        self.assertTrue(res["ok"])
        self.assertEqual(res["warnings"], [])
        raw = self.policy_path.read_bytes()
        # UTF-8, no BOM, LF line endings.
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r\n", raw)
        on_disk = json.loads(raw.decode("utf-8"))
        self.assertEqual(on_disk["target_beta_cap"], 5)
        self.assertEqual(fp.get_fleet_policy(self.policy_path)["target_beta_cap"], 5)
        # A second patch merges onto the persisted state.
        fp.update_fleet_policy({"max_total_seats": 20}, self.policy_path)
        merged = fp.get_fleet_policy(self.policy_path)
        self.assertEqual(merged["target_beta_cap"], 5)
        self.assertEqual(merged["max_total_seats"], 20)
        # Atomic write leaves no temp-file residue.
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["fleet-policy.json"])

    def test_refuses_unsafe_basalt_cap_without_gate(self):
        for bad in (5, 8):
            with self.assertRaises(ValueError) as cm:
                fp.update_fleet_policy({"basalt_pup_cap": bad}, self.policy_path)
            msg = str(cm.exception).lower()
            self.assertIn("kv", msg)
            self.assertIn("thrash", msg)
        # An explicit False gate is not an override.
        with self.assertRaises(ValueError):
            fp.update_fleet_policy(
                {"basalt_pup_cap": 5, "allow_unsafe_basalt_cap": False},
                self.policy_path,
            )
        # Nothing was written for any refused patch.
        self.assertFalse(self.policy_path.exists())

    def test_allows_unsafe_basalt_cap_only_with_gate_and_never_persists_it(self):
        res = fp.update_fleet_policy(
            {"basalt_pup_cap": 6, "allow_unsafe_basalt_cap": True}, self.policy_path
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["policy"]["basalt_pup_cap"], 6)
        self.assertIn("basalt_kv_thrash", _codes(res["warnings"]))
        self.assertNotIn("allow_unsafe_basalt_cap", res["policy"])
        on_disk = json.loads(self.policy_path.read_text(encoding="utf-8"))
        self.assertNotIn("allow_unsafe_basalt_cap", on_disk)
        self.assertEqual(on_disk["basalt_pup_cap"], 6)
        self.assertEqual(fp.get_fleet_policy(self.policy_path)["basalt_pup_cap"], 6)

    def test_rejects_out_of_range_and_malformed_patches(self):
        bad_patches = [
            {"basalt_pup_cap": 0},
            {"basalt_pup_cap": 13},
            {"basalt_pup_cap": True},          # bools are not ints
            {"target_beta_cap": 0},
            {"target_beta_cap": 13},
            {"max_total_seats": 99},
            {"max_total_seats": 0},
            {"max_pups_per_beta": 0},
            {"off_peak_discount_factor": float("nan")},
            {"off_peak_discount_factor": float("inf")},
            {"tight_headroom_ratio": float("nan")},
            {"spillover_model": "llama-99b-ultra"},
            {"spillover_model": ""},
            {"spillover_chain": []},
            {"spillover_chain": ["qwen4", "bogus model!"]},
            {"mystery_key": 1},
        ]
        for patch in bad_patches:
            with self.assertRaises(ValueError, msg=f"expected ValueError for {patch}"):
                fp.validate_policy_patch(patch)
        with self.assertRaises(ValueError):
            fp.validate_policy_patch(["target_beta_cap"])  # non-dict patch

    def test_accepts_valid_custom_values(self):
        clean, warnings = fp.validate_policy_patch({
            "spillover_model": "OpenRouter/meta-llama/llama-4-maverick",
            "spillover_chain": ["qwen4", "deepseek"],
            "tight_headroom_ratio": 1.2,
        })
        self.assertEqual(clean["spillover_model"], "OpenRouter/meta-llama/llama-4-maverick")
        self.assertEqual(clean["spillover_chain"], ["qwen4", "deepseek"])
        self.assertEqual(clean["tight_headroom_ratio"], 1.2)
        self.assertEqual(warnings, [])

    def test_deprecated_off_peak_key_is_validated_but_ignored(self):
        # wp-e3l.27: off_peak_discount_factor is deprecated. A legacy patch
        # carrying it is still accepted (backwards-safe) with an info warning,
        # but never lands in the clean patch and is never persisted.
        clean, warnings = fp.validate_policy_patch({"off_peak_discount_factor": 0.9})
        self.assertEqual(clean, {})
        self.assertNotIn("off_peak_discount_factor", clean)
        self.assertEqual(len(warnings), 1)
        self.assertEqual(warnings[0]["code"], "deprecated_policy_key")
        self.assertEqual(warnings[0]["severity"], "info")
        self.assertIn("deprecated and ignored", warnings[0]["message"])
        # Malformed legacy values still raise ValueError (NaN, Inf, non-number,
        # out of range).
        for bad in (float("nan"), float("inf"), "abc", 0.4, 1.1):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad!r}"):
                fp.validate_policy_patch({"off_peak_discount_factor": bad})
        # The deprecated key never changes the quote hash: a patch carrying it
        # hashes identically to the empty patch.
        pol = fp.get_fleet_policy(self.tmp / "missing.json")
        self.assertEqual(
            fp.compute_policy_quote_hash(pol, {"off_peak_discount_factor": 0.9}),
            fp.compute_policy_quote_hash(pol, {}),
        )
        # An apply carrying the legacy key succeeds but persists nothing.
        res = fp.update_fleet_policy({"off_peak_discount_factor": 0.9}, self.policy_path)
        self.assertTrue(res["ok"])
        self.assertNotIn("off_peak_discount_factor", res["policy"])
        self.assertEqual(_codes(res["warnings"]), ["deprecated_policy_key"])
        on_disk = json.loads(self.policy_path.read_text(encoding="utf-8"))
        self.assertNotIn("off_peak_discount_factor", on_disk)
        self.assertEqual(on_disk, EXPECTED_POLICY)

    def test_legacy_policy_file_with_off_peak_key_is_ignored(self):
        # A pre-wp-e3l.27 on-disk policy file carrying the deprecated key loads
        # cleanly: the key is dropped and the rest normalizes as usual.
        legacy = self.tmp / "legacy-policy.json"
        legacy.write_text(
            json.dumps({
                "basalt_pup_cap": 4,
                "off_peak_discount_factor": 0.85,
                "tight_headroom_ratio": 1.2,
            }),
            encoding="utf-8",
        )
        pol = fp.get_fleet_policy(legacy)
        self.assertNotIn("off_peak_discount_factor", pol)
        self.assertEqual(pol["tight_headroom_ratio"], 1.2)
        self.assertEqual(
            {k: v for k, v in pol.items() if k != "tight_headroom_ratio"},
            {k: v for k, v in EXPECTED_POLICY.items() if k != "tight_headroom_ratio"},
        )

    def test_corrupt_or_missing_policy_file_degrades_to_defaults(self):
        missing = self.tmp / "missing.json"
        self.assertEqual(fp.get_fleet_policy(missing), EXPECTED_POLICY)
        corrupt = self.tmp / "corrupt.json"
        corrupt.write_text("{not json at all", encoding="utf-8")
        self.assertEqual(fp.get_fleet_policy(corrupt), EXPECTED_POLICY)
        partial = self.tmp / "partial.json"
        partial.write_text(
            json.dumps({"basalt_pup_cap": 99, "spillover_model": "bogus",
                        "target_beta_cap": "abc"}),
            encoding="utf-8",
        )
        pol = fp.get_fleet_policy(partial)
        # Invalid per-key values fall back to defaults; valid keys survive.
        self.assertEqual(pol["basalt_pup_cap"], 4)
        self.assertEqual(pol["spillover_model"], "helium")
        self.assertEqual(pol["target_beta_cap"], 3)


# ---------------------------------------------------------------------------
# 2. Worker split: Basalt first, then spillover, then queue
# ---------------------------------------------------------------------------


class TestWorkerSplitAndSpillover(unittest.TestCase):
    def test_within_safe_cap_no_spillover_no_warnings(self):
        for desired in (0, 1, 4):
            with self.subTest(desired=desired):
                res = fp.compute_worker_split(desired, basalt_cap=4)
                self.assertEqual(res["basalt_pups"], desired)
                self.assertEqual(res["spillover_pups"], 0)
                self.assertEqual(res["queued_pups"], 0)
                self.assertEqual(res["effective_pups"], desired)
                self.assertIs(res["kv_thrash_risk"], False)
                self.assertEqual(res["warnings"], [])

    def test_overflow_spills_to_openrouter(self):
        for desired in (5, 6, 8):
            with self.subTest(desired=desired):
                res = fp.compute_worker_split(
                    desired,
                    basalt_cap=4,
                    allow_openrouter_spillover=True,
                    spillover_model="qwen4",
                )
                self.assertEqual(res["basalt_pups"], 4)
                self.assertEqual(res["spillover_pups"], desired - 4)
                self.assertEqual(res["queued_pups"], 0)
                self.assertEqual(res["effective_pups"], desired)
                self.assertEqual(res["spillover_model"], "qwen4")
                self.assertIs(res["kv_thrash_risk"], False)
                self.assertEqual(res["warnings"], [])

    def test_spillover_disabled_queues_the_overflow(self):
        res = fp.compute_worker_split(
            6, basalt_cap=4, allow_openrouter_spillover=False
        )
        self.assertEqual(res["basalt_pups"], 4)
        self.assertEqual(res["spillover_pups"], 0)
        self.assertEqual(res["queued_pups"], 2)
        self.assertEqual(res["effective_pups"], 4)
        self.assertIn("spillover_disabled_throttled", _codes(res["warnings"]))

    def test_unsafe_cap_raises_kv_thrash_warning(self):
        res = fp.compute_worker_split(6, basalt_cap=6)
        self.assertIs(res["kv_thrash_risk"], True)
        thrash = [w for w in res["warnings"] if w["code"] == "basalt_kv_thrash"]
        self.assertEqual(len(thrash), 1)
        self.assertEqual(thrash[0]["severity"], "warn")  # cap <= 6 stays a warning
        # Well past the unsafe ceiling it escalates to critical.
        res8 = fp.compute_worker_split(8, basalt_cap=8)
        crit = [w for w in res8["warnings"] if w["code"] == "basalt_kv_thrash"]
        self.assertEqual(crit[0]["severity"], "critical")

    def test_basalt_offline_pushes_everything_to_spillover_or_queue(self):
        res = fp.compute_worker_split(3, basalt_online=False)
        self.assertEqual(res["basalt_pups"], 0)
        self.assertEqual(res["spillover_pups"], 3)
        self.assertEqual(res["queued_pups"], 0)
        self.assertIn("basalt_offline", _codes(res["warnings"]))
        res_off = fp.compute_worker_split(
            3, allow_openrouter_spillover=False, basalt_online=False
        )
        self.assertEqual(res_off["spillover_pups"], 0)
        self.assertEqual(res_off["queued_pups"], 3)
        off_codes = _codes(res_off["warnings"])
        self.assertIn("basalt_offline", off_codes)
        self.assertIn("spillover_disabled_throttled", off_codes)


# ---------------------------------------------------------------------------
# 3. Fleet pace / runway math
# ---------------------------------------------------------------------------


class TestFleetPaceMath(unittest.TestCase):
    def test_canonical_neon_pace(self):
        # used 31.5%, burn 28.2%/day, reset in 3.88 days, 4 active Betas.
        pace = fp.compute_fleet_pace(
            spend_guard=_neon_guard(),
            sessions=_agy_betas(4),
            policy=None,
            now_epoch=NOW,
        )
        pack = _pack(pace, "neon")
        self.assertEqual(pace["active_pack_id"], "neon")
        self.assertEqual(pack["used_pct"], 31.5)
        self.assertEqual(pack["burn_rate_pct_per_day"], 28.2)
        self.assertEqual(pack["days_to_100pct"], 2.43)
        self.assertEqual(pack["days_to_reset"], 3.88)
        self.assertEqual(pack["pace_status"], "overshooting")
        self.assertEqual(pack["sustainable_burn_pct_per_day"], 17.65)
        self.assertEqual(pack["reference_beta_count"], 4)
        # Recommends stepping the roster down 4 -> 3 Betas, 2 conservative.
        self.assertEqual(pack["recommended_beta_cap"], 3)
        self.assertEqual(pack["conservative_beta_cap"], 2)
        self.assertIn("pace_overshooting", _codes(pace["warnings"]))

    def test_canonical_neon_pace_with_beta_override(self):
        pace = fp.compute_fleet_pace(
            spend_guard=_neon_guard(),
            sessions=None,
            policy=None,
            now_epoch=NOW,
            current_betas_override=4,
        )
        pack = _pack(pace, "neon")
        self.assertEqual(pack["reference_beta_count"], 4)
        self.assertEqual(pack["days_to_100pct"], 2.43)
        self.assertEqual(pack["recommended_beta_cap"], 3)
        self.assertEqual(pack["conservative_beta_cap"], 2)
        # A single Beta cannot be cut further; it stays at 1.
        pace_one = fp.compute_fleet_pace(
            spend_guard=_neon_guard(),
            sessions=None,
            policy=None,
            now_epoch=NOW,
            current_betas_override=1,
        )
        self.assertEqual(_pack(pace_one, "neon")["recommended_beta_cap"], 1)

    def test_tight_pace_holds_steady(self):
        # (100-50)/25 = 2.0 days to 100% vs 1.8 days to reset -> ratio 1.11.
        guard = {
            "priority_chain": [
                _chain_entry("tight-pack", "claude", active=True,
                             used_pct=50.0, burn=25.0, days_to_reset=1.8),
            ],
            "effective_low_spend": False,
        }
        pace = fp.compute_fleet_pace(
            spend_guard=guard, sessions=_agy_betas(3, prefix="cb"),
            policy=None, now_epoch=NOW,
        )
        pack = _pack(pace, "tight-pack")
        self.assertEqual(pack["days_to_100pct"], 2.0)
        self.assertEqual(pack["pace_status"], "tight")
        self.assertEqual(pack["reference_beta_count"], 3)
        self.assertEqual(pack["recommended_beta_cap"], 3)  # hold steady
        self.assertEqual(pack["conservative_beta_cap"], 2)
        self.assertIn("pace_tight", _codes(pace["warnings"]))

    def test_sustainable_pace_with_headroom(self):
        guard = {
            "priority_chain": [
                _chain_entry("calm-pack", "claude", active=True,
                             used_pct=20.0, burn=10.0, days_to_reset=3.0),
            ],
            "effective_low_spend": False,
        }
        pace = fp.compute_fleet_pace(
            spend_guard=guard, sessions=None, policy=None,
            now_epoch=NOW, current_betas_override=3,
        )
        pack = _pack(pace, "calm-pack")
        self.assertEqual(pack["days_to_100pct"], 8.0)
        self.assertEqual(pack["pace_status"], "sustainable")
        self.assertEqual(pack["recommended_beta_cap"], 3)
        self.assertEqual(pack["conservative_beta_cap"], 3)
        self.assertEqual(_codes(pace["warnings"]), [])
        # Zero burn (no runway signal) is also sustainable.
        guard0 = {
            "priority_chain": [
                _chain_entry("zero-burn", "claude", active=True,
                             used_pct=40.0, burn=0.0, days_to_reset=5.0),
            ],
        }
        pace0 = fp.compute_fleet_pace(
            spend_guard=guard0, sessions=None, policy=None, now_epoch=NOW
        )
        pack0 = _pack(pace0, "zero-burn")
        self.assertIsNone(pack0["days_to_100pct"])
        self.assertEqual(pack0["pace_status"], "sustainable")

    def test_exhausted_primary_with_healthy_failover(self):
        guard = {
            "priority_chain": [
                _chain_entry("neon", "antigravity", active=True,
                             used_pct=100.0, burn=28.2, exhausted=True),
                _chain_entry("claude-standby", "claude",
                             used_pct=12.0, burn=2.0, days_to_reset=5.0),
            ],
            "effective_low_spend": False,
        }
        pace = fp.compute_fleet_pace(
            spend_guard=guard, sessions=None, policy=None, now_epoch=NOW
        )
        neon = _pack(pace, "neon")
        self.assertEqual(neon["pace_status"], "exhausted")
        self.assertEqual(neon["recommended_beta_cap"], 0)
        self.assertEqual(neon["conservative_beta_cap"], 0)
        self.assertEqual(neon["days_to_100pct"], 0.0)
        self.assertIs(pace["failover_recommended"], True)
        self.assertEqual(pace["recommended_failover_pack"]["id"], "claude-standby")
        self.assertEqual(
            [p["id"] for p in pace["healthy_failover_packs"]], ["claude-standby"]
        )
        self.assertIs(pace["chain_exhausted"], False)
        self.assertNotIn("chain_exhausted", _codes(pace["warnings"]))

    def test_full_chain_exhaustion(self):
        guard = {
            "priority_chain": [
                _chain_entry("neon", "antigravity", active=True,
                             used_pct=100.0, exhausted=True),
            ],
            "effective_low_spend": False,
        }
        pace = fp.compute_fleet_pace(
            spend_guard=guard, sessions=None, policy=None, now_epoch=NOW
        )
        self.assertIs(pace["chain_exhausted"], True)
        self.assertIs(pace["failover_recommended"], False)
        self.assertIsNone(pace["recommended_failover_pack"])
        self.assertEqual(pace["healthy_failover_packs"], [])
        crit = [w for w in pace["warnings"] if w["code"] == "chain_exhausted"]
        self.assertEqual(len(crit), 1)
        self.assertEqual(crit[0]["severity"], "critical")

    def test_uncapped_platforms_are_sustainable(self):
        guard = {
            "priority_chain": [
                _chain_entry("or-pack", "openrouter", active=True),
                _chain_entry("basalt-pack", "local-basalt"),
            ],
        }
        pace = fp.compute_fleet_pace(
            spend_guard=guard, sessions=None, policy=None, now_epoch=NOW
        )
        for pack_id in ("or-pack", "basalt-pack"):
            with self.subTest(pack=pack_id):
                pack = _pack(pace, pack_id)
                self.assertIs(pack["has_quota_cap"], False)
                self.assertEqual(pack["pace_status"], "sustainable")
                self.assertEqual(pack["recommended_beta_cap"], 3)
                self.assertEqual(pack["conservative_beta_cap"], 3)


# ---------------------------------------------------------------------------
# 4. Live fleet snapshot
# ---------------------------------------------------------------------------


class TestLiveFleetSnapshot(_FleetTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.alpha_cwd = str(self.tmp / "alpha-repo")
        self.beta_cwd = str(self.tmp / "beta-repo")
        self.sessions = [
            _session("thr-alpha-1", "alpha", provider_id="claude"),
            _session("beta-1", "beta", provider_id="claude", project_id="proj_alpha"),
            _session("beta-2", "beta", provider_id="claude"),
            _session("pup-b1", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4", cwd=self.alpha_cwd),
            _session("pup-b2", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4"),
            _session("pup-o1", "pup", provider_id="openrouter", model="qwen4"),
            _session("rev-1", "reviewer", model="vllm/meta-llama-405b"),
            # Rows that must never count toward seats or Basalt slots:
            _session("pup-stop", "pup", status="stopped"),
            _session("pup-arch", "pup", archived=True),
            _session("pup-fin", "pup", finished_at="2026-01-01T00:00:00Z"),
            _session("pup-zomb", "pup", exit_code=0,
                     usage={"subtype": "success"}),
        ]
        self.projects = [
            {"id": "proj_alpha", "slug": "alpha-repo", "name": "Alpha Repo",
             "cwd": self.alpha_cwd, "lead_alpha_handle": "Wolfe",
             "lead_thread_id": "thr-alpha-1"},
            {"id": "proj_beta", "slug": "beta-repo", "name": "Beta Repo",
             "cwd": self.beta_cwd, "lead_thread_id": ""},
        ]
        self.beads_by_project = {
            "proj_alpha": [
                {"id": "epic-1", "title": "Alpha epic", "status": "open",
                 "issue_type": "epic", "priority": 1},
                {"id": "a-1", "title": "one", "status": "open", "parent": "epic-1"},
                {"id": "a-2", "title": "two", "status": "open", "parent": "epic-1"},
                {"id": "a-3", "title": "three", "status": "in_progress"},
                {"id": "a-4", "title": "four", "status": "blocked"},
                {"id": "a-5", "title": "five", "status": "closed"},
            ],
            "proj_beta": [
                {"id": "b-1", "title": "six", "status": "open"},
                {"id": "b-2", "title": "seven", "status": "open",
                 "dependencies": ["b-1"]},
            ],
        }

    def _snapshot(self, **kwargs):
        kwargs.setdefault("sessions", self.sessions)
        kwargs.setdefault("projects", self.projects)
        kwargs.setdefault("beads_by_project", self.beads_by_project)
        kwargs.setdefault("now_epoch", NOW)
        return fp.build_fleet_snapshot(**kwargs)

    def test_filters_out_finished_archived_and_zombie_sessions(self):
        snap = self._snapshot()
        seats = snap["seats"]
        # 7 running rows count; stopped/archived/finished/zombie rows do not.
        self.assertEqual(seats["active_total"], 7)
        self.assertEqual(seats["total"], 7)
        self.assertEqual(seats["active_alphas"], 1)
        self.assertEqual(seats["active_betas"], 2)
        self.assertEqual(seats["active_pups"], 3)
        self.assertEqual(seats["active_reviewers"], 1)
        workers = snap["workers"]
        self.assertEqual(workers["active_workers"], 4)  # pups + reviewers
        self.assertEqual(workers["active_basalt_pups"], 2)
        self.assertEqual(workers["active_vllm_pups"], 1)  # the reviewer
        self.assertEqual(workers["active_spillover_pups"], 1)  # the openrouter pup
        self.assertEqual(seats["seat_label"], "7/15")
        self.assertEqual(seats["max_total_seats"], 15)
        self.assertEqual(seats["available_seats"], 8)
        self.assertEqual(workers["basalt_slot_label"],
                         "2 of 4 Basalt slots in use (2 free)")
        self.assertEqual(workers["basalt_slots_available"], 2)

    def test_backlog_aggregation_and_project_entries(self):
        snap = self._snapshot()
        backlog = snap["backlog"]
        self.assertTrue(backlog["beads_available"])
        self.assertEqual(backlog["projects_count"], 2)
        self.assertEqual(backlog["open"], 5)
        self.assertEqual(backlog["ready"], 4)
        self.assertEqual(backlog["in_progress"], 1)
        self.assertEqual(backlog["blocked"], 1)
        self.assertEqual(backlog["closed"], 1)
        self.assertEqual(backlog["epic_count"], 1)
        alpha = snap["projects"][0]
        self.assertEqual(alpha["project_id"], "proj_alpha")
        self.assertEqual(alpha["lead_status"], "running")
        self.assertEqual(alpha["active_betas"], 1)
        self.assertEqual(alpha["active_pups"], 1)
        self.assertEqual(alpha["open_count"], 3)
        self.assertEqual(alpha["ready_count"], 3)
        self.assertEqual(alpha["epic_count"], 1)
        self.assertEqual(len(alpha["open_epics"]), 1)
        self.assertEqual(alpha["open_epics"][0]["id"], "epic-1")
        self.assertEqual(alpha["open_epics"][0]["open_children"], 2)
        self.assertEqual(alpha["open_epics"][0]["total_children"], 2)
        beta_proj = snap["projects"][1]
        self.assertEqual(beta_proj["lead_status"], "offline")
        self.assertEqual(beta_proj["open_count"], 2)
        self.assertEqual(beta_proj["ready_count"], 1)  # b-2 waits on open b-1
        self.assertEqual(beta_proj["open_epics"], [])
        mini = snap["mini_summary"]
        self.assertEqual(mini["seats_label"], "7/15")
        self.assertEqual(mini["basalt_label"], "2/4")
        self.assertEqual(mini["open_epics"], 1)
        self.assertIsNone(mini["target_alpha"])
        self.assertEqual(snap["warnings"], [])

    def test_project_filter_narrows_scope_and_adds_target_alpha(self):
        snap = self._snapshot(project_id="proj_alpha")
        self.assertEqual(len(snap["projects"]), 1)
        self.assertEqual(snap["backlog"]["projects_count"], 1)
        self.assertEqual(snap["backlog"]["open"], 3)  # alpha rows only
        mini = snap["mini_summary"]
        self.assertEqual(mini["seats_label"], "7/15")
        self.assertEqual(mini["basalt_label"], "2/4")
        self.assertEqual(mini["open_epics"], 1)
        self.assertEqual(mini["target_alpha"], {
            "handle": "Wolfe",
            "thread_id": "thr-alpha-1",
            "status": "running",
            "project_id": "proj_alpha",
            "project_name": "Alpha Repo",
        })
        # The slug also resolves.
        by_slug = self._snapshot(project_id="beta-repo")
        self.assertEqual(len(by_slug["projects"]), 1)
        self.assertEqual(by_slug["projects"][0]["project_id"], "proj_beta")
        # An unknown project yields an empty scope and no target alpha.
        unknown = self._snapshot(project_id="proj_nope")
        self.assertEqual(unknown["projects"], [])
        self.assertIsNone(unknown["mini_summary"]["target_alpha"])

    def test_snapshot_is_pure_and_leaves_policy_dir_untouched(self):
        policy_dir = self.tmp / "policy-dir"
        with mock.patch.dict(
            os.environ, {"WOLFEPACK_FLEET_POLICY_FILE": str(policy_dir / "fp.json")}
        ):
            snap1 = self._snapshot(policy=None)
            snap2 = self._snapshot(policy=None)
            self.assertEqual(snap1, snap2)  # deterministic at a fixed epoch
            self.assertFalse(policy_dir.exists())  # nothing was written
        self.assertFalse(is_under_live_home_state(fp.default_fleet_policy_path()))


# ---------------------------------------------------------------------------
# 5. Two-pass what-if simulator
# ---------------------------------------------------------------------------


class TestTwoPassWhatIfSimulation(unittest.TestCase):
    def test_standard_multi_beta_scenario(self):
        res = fp.simulate_fleet_scenario(
            {"beta_count": 3, "pups_per_beta": 2, "bead_count": 12, "basalt_cap": 4},
            policy=None,
            now_epoch=NOW,
        )
        self.assertTrue(res["ok"])
        self.assertIs(res["read_only"], True)
        p1 = res["pass1_capacity"]
        split = p1["worker_split"]
        self.assertEqual(p1["bead_count"], 12)
        self.assertEqual(p1["desired_pups"], 6)
        self.assertEqual(split["basalt_pups"], 4)
        self.assertEqual(split["spillover_pups"], 2)
        self.assertEqual(split["queued_pups"], 0)
        self.assertEqual(p1["coordination_efficiency"], 0.92)
        self.assertEqual(p1["kv_factor"], 1.0)
        self.assertEqual(p1["effective_parallelism"], 5.52)
        self.assertEqual(p1["beads_per_hour"], 8.49)
        self.assertEqual(p1["estimated_clear_hours"], 1.41)
        self.assertEqual(p1["spillover_share"], 0.3333)
        self.assertEqual(p1["spillover_beads"], 4.0)
        self.assertEqual(p1["estimated_spillover_usd"], 0.0)
        self.assertEqual(p1["spillover_billing_source"], "plan")
        self.assertEqual(p1["local_basalt_usd"], 0.0)
        self.assertIs(p1["stalled"], False)
        p2 = res["pass2_quota_runway"]
        self.assertIs(p2["has_quota_cap"], True)
        self.assertEqual(p2["projected_burn_pct_per_day"], 28.5)
        self.assertEqual(p2["projected_days_to_100pct"], 3.51)
        self.assertEqual(p2["projected_pace_status"], "sustainable")
        self.assertNotIn("off_peak", p2)
        self.assertNotIn("off_peak_factor", p2)
        self.assertNotIn("off_peak", res["scenario"])
        self.assertNotIn("off_peak", res["recommended_settings"])
        rec = res["recommended_settings"]
        self.assertEqual(rec["basalt_cap"], 4)
        self.assertEqual(rec["beta_count"], 3)
        self.assertIs(rec["allow_openrouter_spillover"], True)
        self.assertEqual(rec["spillover_model"], "helium")
        self.assertIn("Clearing 12 bead(s)", res["summary"])
        self.assertEqual(res["warnings"], [])

    def test_zero_backlog_clears_instantly(self):
        res = fp.simulate_fleet_scenario(
            {"beta_count": 3, "bead_count": 0}, policy=None, now_epoch=NOW
        )
        p1 = res["pass1_capacity"]
        self.assertEqual(p1["estimated_clear_hours"], 0.0)
        self.assertEqual(p1["estimated_clear_days"], 0.0)
        self.assertEqual(p1["estimated_spillover_usd"], 0.0)
        self.assertEqual(p1["spillover_beads"], 0.0)
        self.assertIs(p1["stalled"], False)
        self.assertIn("No beads", res["summary"])

    def test_zero_betas_with_backlog_stalls(self):
        res = fp.simulate_fleet_scenario(
            {"beta_count": 0, "bead_count": 5}, policy=None, now_epoch=NOW
        )
        p1 = res["pass1_capacity"]
        self.assertIs(p1["stalled"], True)
        self.assertIsNone(p1["estimated_clear_hours"])
        self.assertEqual(p1["beads_per_hour"], 0.0)
        self.assertIn("scenario_stalled", _codes(res["warnings"]))
        self.assertIn("no_effective_workers", _codes(res["bottlenecks"]))
        self.assertIn("Stalled: 5 bead(s)", res["summary"])

    def test_kv_thrash_penalty_reduces_throughput(self):
        base = {"beta_count": 3, "pups_per_beta": 2, "bead_count": 12}
        safe = fp.simulate_fleet_scenario(
            {**base, "basalt_cap": 4}, policy=None, now_epoch=NOW
        )
        unsafe = fp.simulate_fleet_scenario(
            {**base, "basalt_cap": 6}, policy=None, now_epoch=NOW
        )
        self.assertIn("basalt_kv_thrash", _codes(unsafe["warnings"]))
        self.assertIn("kv_thrash", _codes(unsafe["bottlenecks"]))
        self.assertNotIn("basalt_kv_thrash", _codes(safe["warnings"]))
        up1 = unsafe["pass1_capacity"]
        self.assertEqual(up1["kv_factor"], 0.70)
        self.assertEqual(up1["effective_parallelism"], 3.86)
        self.assertEqual(up1["beads_per_hour"], 5.94)
        self.assertEqual(up1["estimated_clear_hours"], 2.02)
        # The unsafe split is strictly slower than the safe 4+2 split.
        self.assertLess(up1["beads_per_hour"],
                        safe["pass1_capacity"]["beads_per_hour"])
        # ...and the recommendation pulls the cap back to the safe 4.
        self.assertEqual(unsafe["recommended_settings"]["basalt_cap"], 4)

    def _pace_for_exhaustion_case(self, *, healthy_failover: bool):
        chain = [
            _chain_entry("neon", "antigravity", active=True,
                         used_pct=100.0, burn=28.2, exhausted=True),
        ]
        if healthy_failover:
            chain.append(
                _chain_entry("claude-standby", "claude",
                             used_pct=12.0, burn=2.0, days_to_reset=5.0)
            )
        guard = {"priority_chain": chain, "effective_low_spend": False}
        return fp.compute_fleet_pace(
            spend_guard=guard, sessions=None, policy=None, now_epoch=NOW
        )

    def test_exhausted_primary_with_failover_vs_full_chain(self):
        scen = {"beta_count": 2, "bead_count": 6}
        pace_fo = self._pace_for_exhaustion_case(healthy_failover=True)
        res_fo = fp.simulate_fleet_scenario(scen, pace=pace_fo, now_epoch=NOW)
        p2 = res_fo["pass2_quota_runway"]
        self.assertIs(p2["exhausted"], True)
        self.assertEqual(p2["projected_days_to_100pct"], 0.0)
        self.assertEqual(p2["projected_pace_status"], "exhausted")
        self.assertIs(p2["failover_available"], True)
        self.assertIs(p2["chain_exhausted"], False)
        self.assertEqual(p2["recommended_failover_pack"]["id"], "claude-standby")
        self.assertEqual([e["id"] for e in p2["failover_chain"]], ["claude-standby"])
        self.assertIn("quota_runway_short", _codes(res_fo["warnings"]))
        self.assertNotIn("chain_exhausted", _codes(res_fo["warnings"]))

        pace_dead = self._pace_for_exhaustion_case(healthy_failover=False)
        res_dead = fp.simulate_fleet_scenario(scen, pace=pace_dead, now_epoch=NOW)
        p2d = res_dead["pass2_quota_runway"]
        self.assertIs(p2d["failover_available"], False)
        self.assertIs(p2d["chain_exhausted"], True)
        crit = [w for w in res_dead["warnings"] if w["code"] == "chain_exhausted"]
        self.assertEqual(len(crit), 1)
        self.assertEqual(crit[0]["severity"], "critical")
        self.assertIn("chain_exhausted", _codes(res_dead["bottlenecks"]))

    def test_simulate_has_no_fabricated_off_peak_discount_and_ignores_legacy_flag(self):
        pace = fp.compute_fleet_pace(
            spend_guard=_neon_guard(), sessions=_agy_betas(4),
            policy=None, now_epoch=NOW,
        )
        base = {"beta_count": 3, "pups_per_beta": 2, "bead_count": 12}
        omitted = fp.simulate_fleet_scenario(base, pace=pace, now_epoch=NOW)
        off_false = fp.simulate_fleet_scenario(
            {**base, "off_peak": False}, pace=pace, now_epoch=NOW
        )
        off_true = fp.simulate_fleet_scenario(
            {**base, "off_peak": True}, pace=pace, now_epoch=NOW
        )
        for res in (omitted, off_false, off_true):
            p2 = res["pass2_quota_runway"]
            self.assertEqual(p2["per_beta_burn_pct_per_day"], 7.05)  # 28.2 / 4 Betas
            self.assertEqual(p2["projected_burn_pct_per_day"], 21.15)  # 7.05 * 3 (zero 0.85 discount)
            self.assertEqual(p2["projected_days_to_100pct"], 3.24)
            self.assertEqual(p2["projected_pace_status"], "overshooting")
            self.assertNotIn("off_peak", p2)
            self.assertNotIn("off_peak_factor", p2)
            self.assertNotIn("off_peak", res["scenario"])
            self.assertNotIn("off_peak", res["recommended_settings"])
        self.assertEqual(omitted, off_false)
        self.assertEqual(omitted, off_true)

    def test_invalid_inputs_raise_value_error(self):
        bad = [
            {"bead_count": -1},
            {"beta_count": True},
            {"horizon_hours": float("nan")},
            {"horizon_hours": float("inf")},
            {"horizon_hours": 0.5},
            {"avg_hours_per_bead": 0.0},
            {"spillover_model": ""},
            {"spillover_model": "llama-99b-ultra"},
            {"spillover_model": 42},
            {"allow_openrouter_spillover": "yes"},
            {"off_peak": "yes"},
            {"total_pups": 4, "desired_pups": 6},
            {"mystery_key": 1},
        ]
        for scen in bad:
            with self.assertRaises(ValueError, msg=f"expected ValueError for {scen}"):
                fp.simulate_fleet_scenario(scen, now_epoch=NOW)
        with self.assertRaises(ValueError):
            fp.simulate_fleet_scenario(["not-a-dict"], now_epoch=NOW)


# ---------------------------------------------------------------------------
# 6. Stateless fleet quote
# ---------------------------------------------------------------------------


class TestStatelessFleetQuote(_FleetTestBase):
    def _fixtures(self, sessions, guard, policy=None):
        snap = fp.build_fleet_snapshot(
            sessions=sessions, spend_guard=guard, projects=None,
            policy=policy, now_epoch=NOW,
        )
        return snap, snap["pace"]

    def _quote(self, request, sessions, guard, policy=None):
        snap, pace = self._fixtures(sessions, guard, policy)
        return fp.build_fleet_quote(
            request, snapshot=snap, pace=pace, policy=None, now_epoch=NOW
        )

    def test_pure_and_deterministic_with_zero_disk_writes(self):
        sessions = [
            _session("thr-a", "alpha", provider_id="claude"),
            _session("beta-1", "beta", provider_id="claude"),
            _session("beta-2", "beta", provider_id="claude"),
        ]
        req = {"work_size": "task", "est_pups": 2, "bead_count": 3}
        snap, pace = self._fixtures(sessions, _healthy_guard())
        r1 = fp.build_fleet_quote(req, snapshot=snap, pace=pace,
                                  policy=None, now_epoch=NOW)
        r2 = fp.build_fleet_quote(req, snapshot=snap, pace=pace,
                                  policy=None, now_epoch=NOW)
        self.assertEqual(r1, r2)  # identical inputs -> identical output
        self.assertIs(r1["read_only"], True)
        policy_dir = self.tmp / "quote-policy-dir"
        with mock.patch.dict(
            os.environ, {"WOLFEPACK_FLEET_POLICY_FILE": str(policy_dir / "fp.json")}
        ):
            fp.build_fleet_quote(req, snapshot=None, pace=None,
                                 policy=None, now_epoch=NOW)
            self.assertFalse(policy_dir.exists())

    def test_healthy_headroom_dispatches(self):
        sessions = [
            _session("thr-a", "alpha", provider_id="claude"),
            _session("beta-1", "beta", provider_id="claude"),
            _session("beta-2", "beta", provider_id="claude"),
        ]
        res = self._quote(
            {"work_size": "task", "est_pups": 2, "bead_count": 3},
            sessions, _healthy_guard(),
        )
        self.assertEqual(res["recommended_action"], "dispatch")
        self.assertEqual(res["recommended_action_label"], "Dispatch Now")
        self.assertIsNone(res["queue_strategy"])
        self.assertIs(res["read_only"], True)
        self.assertGreater(res["projected_eta_hours"], 0)
        self.assertEqual(res["guardrails_triggered"], [])
        self.assertEqual(res["worker_split"]["basalt_pups"], 2)
        self.assertEqual(res["snapshot_summary"]["active_total"], 3)
        self.assertIn("Dispatch now", res["rationale"])

    def test_spillover_informational_guardrail_still_dispatches(self):
        # 3 of 4 Basalt slots busy; adding 2 more Pups makes 5 total, so the
        # combined plan's #5 Pup rides qwen4 -- an informational guardrail
        # that must NOT block dispatch.
        sessions = [
            _session("thr-a", "alpha", provider_id="claude"),
            _session("pup-b1", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4"),
            _session("pup-b2", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4"),
            _session("pup-b3", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4"),
        ]
        res = self._quote(
            {"work_size": "task", "est_pups": 2, "bead_count": 2},
            sessions, _healthy_guard(),
        )
        self.assertEqual(res["recommended_action"], "dispatch")
        codes = {g["code"]: g for g in res["guardrails_triggered"]}
        self.assertIn("basalt_spillover_active", codes)
        self.assertEqual(codes["basalt_spillover_active"]["severity"], "info")
        # 1 free Basalt slot remains -> 1 of the 2 Pups spills to helium ($0 API cash, Antigravity Plan).
        self.assertEqual(res["worker_split"]["basalt_pups"], 1)
        self.assertEqual(res["worker_split"]["spillover_pups"], 1)
        self.assertEqual(res["worker_split"]["spillover_model"], "helium")
        self.assertEqual(res["projected_cost_usd"], 0.0)

    def test_spillover_batch_cost_is_positive_when_batch_exceeds_slots(self):
        sessions = [
            _session("thr-a", "alpha", provider_id="claude"),
            _session("pup-b1", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4"),
            _session("pup-b2", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4"),
            _session("pup-b3", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4"),
        ]
        # Raise active-agent ceiling to 15 and pin OpenRouter qwen4 spillover
        # here so the initiative batch tests OpenRouter spillover USD pricing.
        res = self._quote(
            {"work_size": "initiative"},
            sessions,
            _healthy_guard(),
            policy={"max_total_active_agents": 15, "spillover_model": "qwen4"},
        )
        self.assertEqual(res["recommended_action"], "dispatch")
        self.assertGreater(res["projected_cost_usd"], 0)
        # 1 free Basalt slot + 5 spillover Pups across 12 beads -> 10 spillover beads * $0.012.
        self.assertEqual(res["projected_cost_usd"], 0.12)
        codes = {g["code"]: g for g in res["guardrails_triggered"]}
        self.assertIn("basalt_spillover_active", codes)
        self.assertEqual(codes["basalt_spillover_active"]["severity"], "info")

    def test_overshooting_quota_queues_until_quota_reset_ignoring_legacy_off_peak_flag(self):
        sessions = [
            _session("thr-a", "alpha", provider_id="claude"),
        ] + _agy_betas(4)
        guard = _neon_guard()
        res_default = self._quote(
            {"work_size": "task", "est_pups": 2, "bead_count": 2},
            sessions, guard,
        )
        res_true = self._quote(
            {"work_size": "task", "est_pups": 2, "bead_count": 2,
             "off_peak_eligible": True},
            sessions, guard,
        )
        res_false = self._quote(
            {"work_size": "task", "est_pups": 2, "bead_count": 2,
             "off_peak_eligible": False},
            sessions, guard,
        )
        for res in (res_default, res_true, res_false):
            self.assertEqual(res["recommended_action"], "queue")
            self.assertEqual(res["queue_strategy"], "quota_reset")
            self.assertIn("Queue Until Quota Reset", res["recommended_action_label"])
            self.assertIn("3.88", res["recommended_action_label"])
            self.assertEqual(res["days_to_reset"], 3.88)
            self.assertEqual(res["snapshot_summary"]["days_to_reset"], 3.88)
            self.assertNotIn("off_peak_eligible", res)
            self.assertEqual(
                {g["code"] for g in res["guardrails_triggered"]},
                {"quota_overshooting"},
            )
            self.assertIn("quota pace is overshooting", res["rationale"])
            self.assertIn("day(s) to reset", res["rationale"])
            self.assertNotIn("off-peak", res["rationale"].lower())
        self.assertEqual(res_default, res_true)
        self.assertEqual(res_default, res_false)

    def test_seats_at_cap_queues_without_false_chain_claims(self):
        # 14/15 seats already active; an epic (+4 Pups, +2 Betas) blows the cap.
        sessions = [
            _session("thr-a", "alpha", provider_id="claude"),
            _session("beta-1", "beta", provider_id="claude"),
            _session("beta-2", "beta", provider_id="claude"),
            _session("beta-3", "beta", provider_id="claude"),
            _session("rev-1", "reviewer", provider_id="claude"),
        ]
        sessions += [
            _session(f"pup-o{i}", "pup", provider_id="openrouter", model="qwen4")
            for i in range(1, 10)
        ]
        self.assertEqual(len(sessions), 14)
        res = self._quote({"work_size": "epic"}, sessions, _healthy_guard())
        self.assertEqual(res["recommended_action"], "queue")
        self.assertEqual(res["queue_strategy"], "capacity")
        self.assertEqual(res["recommended_action_label"], "Queue")
        codes = {g["code"] for g in res["guardrails_triggered"]}
        self.assertEqual(codes, {"seats_at_cap"})
        self.assertIn("seat cap", res["rationale"])
        # The quota chain is healthy: the rationale must not claim exhaustion.
        self.assertNotIn("exhausted", res["rationale"].lower())
        self.assertNotIn("chain_exhausted", codes)

    def test_chain_exhausted_queues(self):
        sessions = [
            _session("thr-a", "alpha", provider_id="antigravity"),
        ] + _agy_betas(2)
        guard = {
            "priority_chain": [
                _chain_entry("neon", "antigravity", active=True,
                             used_pct=100.0, exhausted=True),
            ],
            "effective_low_spend": False,
        }
        res = self._quote(
            {"work_size": "task", "est_pups": 1, "bead_count": 1}, sessions, guard
        )
        self.assertEqual(res["recommended_action"], "queue")
        self.assertEqual(res["queue_strategy"], "quota_reset")
        self.assertEqual(res["recommended_action_label"], "Queue Until Quota Reset")
        codes = {g["code"] for g in res["guardrails_triggered"]}
        self.assertIn("chain_exhausted", codes)
        self.assertIn("primary_pack_exhausted", codes)
        self.assertIn("the quota chain is exhausted", res["rationale"])

    def test_basalt_full_without_spillover_queues(self):
        sessions = [
            _session("thr-a", "alpha", provider_id="claude"),
        ] + [
            _session(f"pup-b{i}", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4")
            for i in range(1, 5)
        ]
        policy = {"allow_openrouter_spillover": False}
        res = self._quote(
            {"work_size": "task", "est_pups": 1, "bead_count": 1},
            sessions, _healthy_guard(), policy=policy,
        )
        self.assertEqual(res["recommended_action"], "queue")
        self.assertEqual(res["queue_strategy"], "local_basalt")
        self.assertEqual(res["recommended_action_label"], "Local-Basalt Queue")
        codes = {g["code"] for g in res["guardrails_triggered"]}
        self.assertEqual(codes, {"basalt_slots_full_no_spillover"})
        self.assertIn("Basalt slots are full and spillover is disabled",
                      res["rationale"])

    def test_days_to_reset_sanitizes_zero_negative_none_and_nan(self):
        sessions = [_session("thr-a", "alpha", provider_id="antigravity")] + _agy_betas(2)
        for bad_days in (None, 0, 0.0, -2.5, float("nan")):
            guard = {
                "priority_chain": [
                    _chain_entry("neon", "antigravity", active=True,
                                 used_pct=100.0, exhausted=True, days_to_reset=None),
                ],
                "effective_low_spend": False,
            }
            snap = fp.build_fleet_snapshot(
                sessions=sessions, spend_guard=guard, projects=None, now_epoch=NOW
            )
            pace = snap["pace"]
            pace["packs"][0]["days_to_reset"] = bad_days
            res = fp.build_fleet_quote(
                {"work_size": "task", "est_pups": 1, "bead_count": 1},
                snapshot=snap, pace=pace, policy=None, now_epoch=NOW,
            )
            self.assertEqual(res["recommended_action"], "queue", msg=f"bad_days={bad_days!r}")
            self.assertEqual(res["queue_strategy"], "quota_reset", msg=f"bad_days={bad_days!r}")
            self.assertIsNone(res["days_to_reset"], msg=f"bad_days={bad_days!r}")
            self.assertIsNone(res["snapshot_summary"]["days_to_reset"], msg=f"bad_days={bad_days!r}")
            self.assertEqual(res["recommended_action_label"], "Queue Until Quota Reset")

    def test_quota_tight_large_work_queues_until_quota_reset(self):
        # 50% used, 10%/day burn -> 5.0 days to 100% vs 4.8 days to reset -> ratio 1.04 < 1.15 -> tight!
        sessions = [_session("thr-a", "alpha", provider_id="claude"),
                    _session("beta-1", "beta", provider_id="claude")]
        guard = {
            "priority_chain": [
                _chain_entry("claude-main", "claude", active=True,
                             used_pct=50.0, burn=10.0, days_to_reset=4.8),
            ],
            "effective_low_spend": False,
        }
        res = self._quote({"work_size": "epic"}, sessions, guard)
        self.assertEqual(res["recommended_action"], "queue")
        self.assertEqual(res["queue_strategy"], "quota_reset")
        self.assertIn("Queue Until Quota Reset", res["recommended_action_label"])
        self.assertEqual(res["days_to_reset"], 4.8)
        self.assertIn("4.8", res["recommended_action_label"])
        self.assertIn("quota headroom is tight for large work", res["rationale"])

    def test_low_spend_epic_with_basalt_offline_queues_as_capacity_not_local_basalt(self):
        sessions = [_session("thr-a", "alpha", provider_id="claude")]
        guard = dict(_healthy_guard(), effective_low_spend=True)
        snap = fp.build_fleet_snapshot(
            sessions=sessions, spend_guard=guard, projects=None,
            basalt_online=False, now_epoch=NOW,
        )
        res = fp.build_fleet_quote(
            {"work_size": "epic"},
            snapshot=snap, pace=snap["pace"], policy=None, now_epoch=NOW,
        )
        self.assertEqual(res["recommended_action"], "queue")
        self.assertEqual(res["queue_strategy"], "capacity")
        self.assertEqual(res["recommended_action_label"], "Queue")
        self.assertEqual(res["worker_split"]["basalt_pups"], 0)
        self.assertIn("Low-Spend Mode is active for large work", res["rationale"])

    def test_days_to_reset_sanitized_for_zero_negative_and_none(self):
        sessions = [_session("thr-a", "alpha", provider_id="antigravity")] + _agy_betas(4)
        for bad_days in (0, 0.0, -2.5, None):
            guard = {
                "priority_chain": [
                    _chain_entry(
                        "neon", "antigravity", active=True,
                        used_pct=96.0, burn=28.2, days_to_reset=bad_days,
                    ),
                ],
                "effective_low_spend": False,
            }
            snap = fp.build_fleet_snapshot(
                sessions=sessions, spend_guard=guard, projects=None, now_epoch=NOW,
            )
            # Also force the exact bad value on pace/pack directly so fallback is exercised.
            pace = snap["pace"]
            for pack in pace.get("packs", []):
                pack["days_to_reset"] = bad_days
            res = fp.build_fleet_quote(
                {"work_size": "task", "est_pups": 1, "bead_count": 1},
                snapshot=snap, pace=pace, policy=None, now_epoch=NOW,
            )
            self.assertEqual(res["recommended_action"], "queue", f"bad_days={bad_days}")
            self.assertEqual(res["queue_strategy"], "quota_reset", f"bad_days={bad_days}")
            self.assertEqual(res["recommended_action_label"], "Queue Until Quota Reset", f"bad_days={bad_days}")
            self.assertIsNone(res["days_to_reset"], f"bad_days={bad_days}")
            self.assertIsNone(res["snapshot_summary"]["days_to_reset"], f"bad_days={bad_days}")
            self.assertNotIn("(~", res["recommended_action_label"])

    def test_quota_tight_large_work_queues_until_quota_reset(self):
        sessions = [_session("thr-a", "alpha", provider_id="claude")]
        # Used 50%, burn 10%/day -> 5.0 days to 100% vs 4.6 days to reset (ratio ~1.09 < 1.15 tight).
        guard = {
            "priority_chain": [
                _chain_entry("claude-main", "claude", active=True,
                             used_pct=50.0, burn=10.0, days_to_reset=4.6),
            ],
            "effective_low_spend": False,
        }
        res = self._quote({"work_size": "epic"}, sessions, guard)
        self.assertEqual(res["recommended_action"], "queue")
        self.assertEqual(res["queue_strategy"], "quota_reset")
        self.assertEqual(res["recommended_action_label"], "Queue Until Quota Reset (~4.6d)")
        self.assertEqual(res["days_to_reset"], 4.6)
        self.assertIn("quota_tight", {g["code"] for g in res["guardrails_triggered"]})
        self.assertIn("quota headroom is tight for large work", res["rationale"])

    def test_invalid_requests_raise_value_error(self):
        bad = [
            {"work_size": "mega-epic"},
            {"est_pups": -1},
            {"bead_count": -2},
            {"priority": 9},
            {"off_peak_eligible": "yes"},
            {"unknown_key": 1},
        ]
        for req in bad:
            with self.assertRaises(ValueError, msg=f"expected ValueError for {req}"):
                fp.build_fleet_quote(req, snapshot=None, pace=None,
                                     policy=None, now_epoch=NOW)
        with self.assertRaises(ValueError):
            fp.build_fleet_quote(["not-a-dict"], now_epoch=NOW)


# ---------------------------------------------------------------------------
# 7. HTTP API integration against a real WolfeDenServer
# ---------------------------------------------------------------------------


class TestFleetHttpApiIntegration(_FleetTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.alpha_cwd = str(self.tmp / "alpha-repo")
        self.beta_cwd = str(self.tmp / "beta-repo")
        self.sessions = [
            _session("thr-alpha-1", "alpha", provider_id="claude",
                     project_id="proj_alpha"),
            _session("beta-1", "beta", provider_id="antigravity",
                     project_id="proj_alpha"),
            _session("beta-2", "beta", provider_id="antigravity"),
            _session("pup-b1", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4", cwd=self.alpha_cwd),
            _session("pup-b2", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4"),
            _session("pup-o1", "pup", provider_id="openrouter", model="qwen4"),
            # Non-running rows: filtered out of every count.
            _session("pup-stop", "pup", status="stopped",
                     provider_id="local-basalt", model="qwen4-35b-a3b-nvfp4"),
            _session("pup-zomb", "pup", provider_id="local-basalt",
                     model="qwen4-35b-a3b-nvfp4", exit_code=0,
                     usage={"subtype": "success"}),
        ]
        self.spend_guard = {
            "active_pack": {
                "id": "neon", "name": "Neon",
                "platform": "antigravity", "platform_label": "Neon",
            },
            "priority_chain": [
                _chain_entry("neon", "antigravity", active=True,
                             used_pct=31.5, burn=28.2, days_to_reset=3.88),
                _chain_entry("claude-standby", "claude",
                             used_pct=10.0, burn=1.5, days_to_reset=5.0),
            ],
            "effective_low_spend": False,
        }
        self.projects_state = {
            "projects": [
                {"id": "proj_alpha", "slug": "alpha-repo", "name": "Alpha Repo",
                 "cwd": self.alpha_cwd, "lead_alpha_handle": "Wolfe",
                 "lead_thread_id": "thr-alpha-1"},
                {"id": "proj_beta", "slug": "beta-repo", "name": "Beta Repo",
                 "cwd": self.beta_cwd, "lead_thread_id": ""},
            ],
            "thread_projects": {"thr-alpha-1": "proj_alpha"},
        }
        self.alpha_beads = [
            {"id": "epic-1", "title": "Alpha epic", "status": "open",
             "issue_type": "epic", "priority": 1},
            {"id": "a-1", "title": "one", "status": "open", "parent": "epic-1"},
            {"id": "a-2", "title": "two", "status": "open", "parent": "epic-1"},
            {"id": "a-3", "title": "three", "status": "in_progress"},
            {"id": "a-4", "title": "four", "status": "blocked"},
            {"id": "a-5", "title": "five", "status": "closed"},
        ]
        self.beta_beads = [
            {"id": "b-1", "title": "six", "status": "open"},
            {"id": "b-2", "title": "seven", "status": "open",
             "dependencies": ["b-1"]},
        ]
        # Mock every read-only data adapter the shared service calls.
        self._patch_module("_list_sessions",
                           lambda: [dict(s) for s in self.sessions])
        self._patch_module("_compute_spend_guard",
                           lambda *a, **k: json.loads(json.dumps(self.spend_guard)))
        self._patch_module("_list_beads_for_fleet", self._fake_list_beads)
        self._patch_module("_is_basalt_online_for_fleet", lambda: True)
        proj_patcher = mock.patch.object(
            _srv._projects, "load_projects_state",
            lambda *a, **k: json.loads(json.dumps(self.projects_state)),
        )
        proj_patcher.start()
        self.addCleanup(proj_patcher.stop)
        # Keep the test output quiet.
        log_patcher = mock.patch.object(
            _srv.WolfeDenHandler, "log_message", lambda *a, **k: None
        )
        log_patcher.start()
        self.addCleanup(log_patcher.stop)
        # Force a fresh shared service per test (it binds the policy path once).
        self.addCleanup(setattr, _srv, "_FLEET_PLANNER_SERVICE", None)
        _srv._FLEET_PLANNER_SERVICE = None

    def _patch_module(self, name, fn):
        patcher = mock.patch.object(_srv, name, fn)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _fake_list_beads(self, cwd):
        cwd_key = str(cwd or "")
        if cwd_key == self.alpha_cwd:
            return [dict(b) for b in self.alpha_beads]
        if cwd_key == self.beta_cwd:
            return [dict(b) for b in self.beta_beads]
        return None

    def _start_server(self):
        httpd = _srv.WolfeDenServer(("127.0.0.1", 0), _srv.WolfeDenHandler)
        port = httpd.server_address[1]
        # A short poll interval keeps shutdown() from blocking ~0.5s per test.
        t = threading.Thread(
            target=lambda: httpd.serve_forever(poll_interval=0.05), daemon=True
        )
        t.start()

        def stop():
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=5)

        self.addCleanup(stop)
        return f"http://127.0.0.1:{port}"

    @staticmethod
    def _req(base, method, path, body=None, raw=None):
        data = raw
        if data is None and body is not None:
            data = json.dumps(body).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        req = urllib.request.Request(base + path, data=data, headers=headers,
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

    # -- GET /api/fleet/snapshot ------------------------------------------------

    def test_snapshot_endpoint(self):
        base = self._start_server()
        code, data = self._req(base, "GET", "/api/fleet/snapshot")
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        for key in ("seats", "workers", "quota", "pace", "backlog", "projects",
                    "mini_summary", "policy", "warnings"):
            self.assertIn(key, data)
        seats = data["seats"]
        self.assertEqual(seats["active_total"], 6)  # 1 alpha + 2 betas + 3 pups
        self.assertEqual(seats["seat_label"], "6/15")
        self.assertEqual(seats["active_alphas"], 1)
        self.assertEqual(seats["active_betas"], 2)
        self.assertEqual(seats["active_pups"], 3)
        workers = data["workers"]
        self.assertEqual(workers["active_basalt_pups"], 2)
        self.assertEqual(workers["active_spillover_pups"], 1)
        self.assertEqual(workers["basalt_slots_available"], 2)
        quota = data["quota"]
        self.assertEqual(quota["pack_id"], "neon")
        self.assertEqual(quota["pace_status"], "overshooting")
        self.assertEqual(quota["used_pct"], 31.5)
        self.assertEqual(quota["days_to_100pct"], 2.43)
        backlog = data["backlog"]
        self.assertEqual(backlog["projects_count"], 2)
        self.assertEqual(backlog["open"], 5)
        self.assertEqual(backlog["ready"], 4)
        self.assertEqual(backlog["in_progress"], 1)
        self.assertEqual(backlog["blocked"], 1)
        self.assertEqual(backlog["closed"], 1)
        self.assertEqual(backlog["epic_count"], 1)
        mini = data["mini_summary"]
        self.assertEqual(mini["seats_label"], "6/15")
        self.assertEqual(mini["basalt_label"], "2/4")
        self.assertEqual(mini["open_epics"], 1)
        self.assertIsNone(mini["target_alpha"])
        alpha = data["projects"][0]
        self.assertEqual(alpha["project_id"], "proj_alpha")
        self.assertEqual(alpha["lead_status"], "running")
        self.assertEqual(alpha["active_betas"], 1)
        self.assertEqual(alpha["active_pups"], 1)
        # Pure read: no policy file may be created by a GET.
        self.assertFalse(self.policy_path.exists())

    def test_snapshot_endpoint_project_filter(self):
        base = self._start_server()
        code, data = self._req(base, "GET", "/api/fleet/snapshot?project_id=proj_alpha")
        self.assertEqual(code, 200)
        self.assertEqual(len(data["projects"]), 1)
        self.assertEqual(data["backlog"]["open"], 3)  # alpha rows only
        mini = data["mini_summary"]
        self.assertEqual(mini["seats_label"], "6/15")
        self.assertEqual(mini["basalt_label"], "2/4")
        self.assertEqual(mini["open_epics"], 1)
        self.assertEqual(mini["target_alpha"], {
            "handle": "Wolfe",
            "thread_id": "thr-alpha-1",
            "status": "running",
            "project_id": "proj_alpha",
            "project_name": "Alpha Repo",
        })
        self.assertFalse(self.policy_path.exists())

    # -- POST /api/fleet/simulate -------------------------------------------------

    def test_simulate_endpoint(self):
        base = self._start_server()
        code, data = self._req(
            base, "POST", "/api/fleet/simulate",
            {"beta_count": 2, "pups_per_beta": 2, "bead_count": 6},
        )
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertIs(data["read_only"], True)
        self.assertIn("pass1_capacity", data)
        self.assertIn("pass2_quota_runway", data)
        self.assertEqual(data["pass1_capacity"]["bead_count"], 6)
        self.assertEqual(data["scenario"]["beta_count"], 2)
        # Empty body is a valid default scenario.
        code2, data2 = self._req(base, "POST", "/api/fleet/simulate", raw=b"")
        self.assertEqual(code2, 200)
        self.assertTrue(data2["ok"])
        # Malformed input -> 400.
        code3, _ = self._req(base, "POST", "/api/fleet/simulate",
                             raw=b'{"beta_count": ')
        self.assertEqual(code3, 400)
        code4, _ = self._req(base, "POST", "/api/fleet/simulate", raw=b"[1, 2]")
        self.assertEqual(code4, 400)
        code5, _ = self._req(base, "POST", "/api/fleet/simulate",
                             {"beta_count": "abc"})
        self.assertEqual(code5, 400)
        code6, _ = self._req(base, "POST", "/api/fleet/simulate",
                             {"mystery": 1})
        self.assertEqual(code6, 400)
        self.assertFalse(self.policy_path.exists())

    # -- POST /api/fleet/quote -----------------------------------------------------

    def test_quote_endpoint(self):
        base = self._start_server()
        # Feature (+2 pups, +1 beta = 9 <= 10 ceiling): overshooting quota -> queue until quota reset.
        code, data = self._req(base, "POST", "/api/fleet/quote",
                               {"work_size": "feature"})
        self.assertEqual(code, 200)
        self.assertIs(data["read_only"], True)
        self.assertEqual(data["work_size"], "feature")
        self.assertEqual(data["recommended_action"], "queue")
        self.assertEqual(data["queue_strategy"], "quota_reset")
        self.assertIn("Queue Until Quota Reset", data["recommended_action_label"])
        codes = {g["code"] for g in data["guardrails_triggered"]}
        self.assertIn("quota_overshooting", codes)
        self.assertIn("basalt_builder_queue_first", codes)
        # Epic (+4 pups, +2 betas = 12 > 10 workstation ceiling) -> queues!
        code_ep, data_ep = self._req(base, "POST", "/api/fleet/quote",
                                     {"work_size": "epic"})
        self.assertEqual(code_ep, 200)
        self.assertEqual(data_ep["recommended_action"], "queue")
        ep_codes = {g["code"] for g in data_ep["guardrails_triggered"]}
        self.assertIn("active_agents_ceiling_exceeded", ep_codes)
        self.assertIn("basalt_spillover_active", ep_codes)
        # Invalid payloads -> 400.
        code2, _ = self._req(base, "POST", "/api/fleet/quote",
                             {"work_size": "mega-epic"})
        self.assertEqual(code2, 400)
        code3, _ = self._req(base, "POST", "/api/fleet/quote",
                             {"est_pups": -1})
        self.assertEqual(code3, 400)
        code4, _ = self._req(base, "POST", "/api/fleet/quote", raw=b"{oops")
        self.assertEqual(code4, 400)
        self.assertFalse(self.policy_path.exists())

    # -- GET /api/fleet/pace --------------------------------------------------------

    def test_pace_endpoint(self):
        base = self._start_server()
        code, data = self._req(base, "GET", "/api/fleet/pace")
        self.assertEqual(code, 200)
        self.assertEqual(data["active_pack_id"], "neon")
        pack = data["packs"][0]
        self.assertEqual(pack["days_to_100pct"], 2.43)
        self.assertEqual(pack["days_to_reset"], 3.88)
        self.assertEqual(pack["pace_status"], "overshooting")
        # Two Antigravity Betas observed -> the roster recommendation trims to 1.
        self.assertEqual(pack["reference_beta_count"], 2)
        self.assertEqual(pack["recommended_beta_cap"], 1)
        self.assertEqual(
            [p["id"] for p in data["healthy_failover_packs"]], ["claude-standby"]
        )
        self.assertFalse(data["chain_exhausted"])
        # An explicit override wins over the observed count.
        code2, data2 = self._req(base, "GET", "/api/fleet/pace?betas=4")
        self.assertEqual(code2, 200)
        pack2 = data2["packs"][0]
        self.assertEqual(pack2["reference_beta_count"], 4)
        self.assertEqual(pack2["recommended_beta_cap"], 3)
        self.assertEqual(pack2["conservative_beta_cap"], 2)
        # Empty betas param is ignored; garbage is rejected.
        code3, _ = self._req(base, "GET", "/api/fleet/pace?betas=")
        self.assertEqual(code3, 200)
        for bad in ("?betas=abc", "?betas=99", "?betas=0", "?betas=-2"):
            code, err = self._req(base, "GET", f"/api/fleet/pace{bad}")
            self.assertEqual(code, 400, f"expected 400 for {bad}")
            self.assertIn("betas", err.get("error", ""))

    # -- GET / PATCH /api/fleet/policy ----------------------------------------------

    def test_policy_endpoint_read(self):
        base = self._start_server()
        code, data = self._req(base, "GET", "/api/fleet/policy")
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["policy"], EXPECTED_POLICY)
        self.assertEqual(data["guardrails"]["safe_basalt_pup_cap"], 4)
        self.assertEqual(data["guardrails"]["max_unsafe_basalt_pup_cap"], 12)
        self.assertEqual(data["guardrails"]["default_spillover_chain"],
                         ["helium", "qwen4", "deepseek", "glm"])
        # A plain read must not create the policy file.
        self.assertFalse(self.policy_path.exists())

    def test_policy_endpoint_patch_valid_and_persisted(self):
        base = self._start_server()
        code, data = self._req(base, "PATCH", "/api/fleet/policy",
                               {"target_beta_cap": 5})
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["policy"]["target_beta_cap"], 5)
        self.assertEqual(data["warnings"], [])
        # Persisted on disk and visible to a subsequent GET.
        raw = self.policy_path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        on_disk = json.loads(raw.decode("utf-8"))
        self.assertEqual(on_disk["target_beta_cap"], 5)
        code2, data2 = self._req(base, "GET", "/api/fleet/policy")
        self.assertEqual(code2, 200)
        self.assertEqual(data2["policy"]["target_beta_cap"], 5)

    def test_policy_endpoint_patch_unsafe_cap_gate(self):
        base = self._start_server()
        before = self.policy_path.read_bytes() if self.policy_path.exists() else None
        # Without the explicit gate -> 400 and nothing written.
        code, err = self._req(base, "PATCH", "/api/fleet/policy",
                              {"basalt_pup_cap": 6})
        self.assertEqual(code, 400)
        self.assertIn("thrash", err.get("error", "").lower())
        after = self.policy_path.read_bytes() if self.policy_path.exists() else None
        self.assertEqual(before, after)
        # With the gate -> 200, a KV-thrash warning, and the gate never persists.
        code2, data2 = self._req(base, "PATCH", "/api/fleet/policy",
                                 {"basalt_pup_cap": 6,
                                  "allow_unsafe_basalt_cap": True})
        self.assertEqual(code2, 200)
        self.assertEqual(data2["policy"]["basalt_pup_cap"], 6)
        self.assertIn("basalt_kv_thrash",
                      [w["code"] for w in data2["warnings"]])
        self.assertNotIn("allow_unsafe_basalt_cap", data2["policy"])
        on_disk = json.loads(self.policy_path.read_text(encoding="utf-8"))
        self.assertNotIn("allow_unsafe_basalt_cap", on_disk)
        self.assertEqual(on_disk["basalt_pup_cap"], 6)
        code3, data3 = self._req(base, "GET", "/api/fleet/policy")
        self.assertEqual(code3, 200)
        self.assertEqual(data3["policy"]["basalt_pup_cap"], 6)

    def test_policy_endpoint_patch_invalid_bodies(self):
        base = self._start_server()
        code, _ = self._req(base, "PATCH", "/api/fleet/policy", raw=b"{oops")
        self.assertEqual(code, 400)
        code2, _ = self._req(base, "PATCH", "/api/fleet/policy",
                             {"mystery": 1})
        self.assertEqual(code2, 400)
        code3, _ = self._req(base, "PATCH", "/api/fleet/policy",
                             {"off_peak_discount_factor": float("nan")})
        # json.dumps renders NaN, which the strict validator must reject.
        self.assertEqual(code3, 400)
        self.assertFalse(self.policy_path.exists())

    def test_policy_patch_locked_but_read_only_routes_open_in_demo_mode(self):
        base = self._start_server()
        with mock.patch.object(_srv, "DEMO_MODE", True):
            code, err = self._req(base, "PATCH", "/api/fleet/policy",
                                  {"target_beta_cap": 9})
            self.assertEqual(code, 403)
            self.assertIn("demo", err.get("error", "").lower())
            # Read-only fleet routes stay open in demo mode.
            for method, path, body in (
                ("GET", "/api/fleet/policy", None),
                ("GET", "/api/fleet/snapshot", None),
                ("GET", "/api/fleet/pace", None),
                ("POST", "/api/fleet/simulate", {"beta_count": 1}),
                ("POST", "/api/fleet/quote", {"work_size": "task"}),
            ):
                got, _ = self._req(base, method, path, body=body)
                self.assertEqual(got, 200, f"{method} {path} must work in demo mode")
        self.assertFalse(self.policy_path.exists())


class TestRetro2BasaltSplitCeilingAndTieredReviewers(_FleetTestBase):
    """Coverage for wp-4yc.5 (2B/2R Basalt budget, 10-agent ceiling, queue-first
    Builders) and wp-4yc.7 (calibrated glm-pro cost prior + tiered reviewer notes)."""

    def test_role_aware_policy_defaults_and_validation(self):
        pol = fp.get_fleet_policy(self.tmp / "missing.json")
        self.assertEqual(pol["max_basalt_builders"], 2)
        self.assertEqual(pol["max_basalt_reviewers"], 2)
        self.assertEqual(pol["basalt_pup_cap"], 4)
        self.assertEqual(pol["max_total_active_agents"], 10)
        self.assertEqual(pol["builder_spillover_policy"], "queue")

        # Raising builders > 2 or agents > 12 emits explicit guardrail warnings.
        clean, warnings = fp.validate_policy_patch({
            "max_basalt_builders": 3,
            "max_total_active_agents": 14,
            "builder_spillover_policy": "spillover",
        })
        self.assertEqual(clean["max_basalt_builders"], 3)
        self.assertEqual(clean["max_total_active_agents"], 14)
        self.assertEqual(clean["builder_spillover_policy"], "spillover")
        codes = _codes(warnings)
        self.assertIn("basalt_builder_cap_unsafe", codes)
        self.assertIn("active_agents_ceiling_unsafe", codes)

        with self.assertRaises(ValueError):
            fp.validate_policy_patch({"builder_spillover_policy": "flash_yolo"})
        with self.assertRaises(ValueError):
            fp.validate_policy_patch({"max_basalt_builders": 0})
        with self.assertRaises(ValueError):
            fp.validate_policy_patch({"max_total_active_agents": 0})

    def test_queue_first_builder_split_queues_excess_builders_for_local_basalt(self):
        res = fp.compute_worker_split(
            4,
            basalt_cap=4,
            max_basalt_builders=2,
            max_basalt_reviewers=2,
            desired_reviewers=2,
            builder_spillover_policy="queue",
            allow_openrouter_spillover=True,
        )
        self.assertEqual(res["basalt_builders"], 2)
        self.assertEqual(res["basalt_reviewers"], 2)
        self.assertEqual(res["queued_builders"], 2)
        self.assertEqual(res["queued_pups"], 2)
        self.assertEqual(res["spillover_pups"], 0)
        self.assertEqual(res["builder_spillover_policy"], "queue")
        self.assertIn("builder_queue_first", _codes(res["warnings"]))

    def test_snapshot_tracks_role_split_10_agent_ceiling_and_reviewer_routing(self):
        sessions = [
            _session("a1", "alpha", provider_id="claude"),
            _session("b1", "beta", provider_id="antigravity"),
            _session("b2", "beta", provider_id="antigravity"),
            _session("b3", "beta", provider_id="antigravity"),
            # 3 Builders on Basalt (> 2 Builder budget!) + 1 Reviewer on Basalt.
            _session("p1", "pup", provider_id="local-basalt", model="local-basalt"),
            _session("p2", "pup", provider_id="local-basalt", model="local-basalt"),
            _session("p3", "pup", provider_id="local-basalt", model="local-basalt"),
            _session("r1", "reviewer", provider_id="local-basalt", model="local-basalt"),
            # 3 more cloud workers -> 11 active agents total (> 10 ceiling).
            _session("p4", "pup", provider_id="openrouter", model="qwen4"),
            _session("p5", "pup", provider_id="openrouter", model="qwen4"),
            _session("r2", "reviewer", provider_id="openrouter", model="glm-pro"),
        ]
        snap = fp.build_fleet_snapshot(
            sessions=sessions, spend_guard=_healthy_guard(), now_epoch=NOW
        )
        self.assertEqual(snap["seats"]["max_total_active_agents"], 10)
        self.assertIs(snap["seats"]["active_agents_ceiling_exceeded"], True)
        self.assertEqual(snap["workers"]["active_basalt_builders"], 3)
        self.assertEqual(snap["workers"]["active_basalt_reviewers"], 1)
        self.assertEqual(snap["workers"]["max_basalt_builders"], 2)
        self.assertEqual(snap["workers"]["max_basalt_reviewers"], 2)
        self.assertEqual(snap["workers"]["builder_spillover_policy"], "queue")
        # Under queue-first Builder policy, the 3rd live Basalt Builder models as queued, not spilled.
        self.assertEqual(snap["workers"]["queued_builders"], 1)
        self.assertEqual(snap["workers"]["spillover_pups"], 0)

        codes = _codes(snap["warnings"])
        self.assertIn("basalt_builders_over_cap", codes)
        self.assertIn("active_agents_ceiling_exceeded", codes)

        rr = snap["workers"]["reviewer_routing"]
        self.assertEqual(rr["routine_model"], "local-basalt")
        self.assertEqual(rr["routine_est_cost_usd"], 0.0)
        self.assertEqual(rr["deep_model"], "glm-pro")
        self.assertEqual(rr["deep_effort"], "medium")
        self.assertEqual(rr["deep_max_turns"], 25)
        self.assertEqual(rr["deep_est_cost_usd"], fp.MODEL_COST_USD_PER_PUP_TASK["glm-pro"])
        self.assertGreater(fp.MODEL_COST_USD_PER_PUP_TASK["glm-pro"], 0.08)
        self.assertIn("local-basalt", rr["note"])
        self.assertIn("glm-pro", rr["note"])

    def test_quote_enforces_10_agent_ceiling_and_surfaces_queue_first_and_tiered_reviewers(self):
        # 8 active agents + feature (+2 pups, +1 beta = +3 -> 11 > 10 ceiling, <= 15 seats).
        sessions = [
            _session("a1", "alpha", provider_id="claude"),
            _session("b1", "beta", provider_id="claude"),
            _session("b2", "beta", provider_id="claude"),
            _session("p1", "pup", provider_id="local-basalt", model="local-basalt"),
            _session("p2", "pup", provider_id="local-basalt", model="local-basalt"),
            _session("p3", "pup", provider_id="openrouter", model="qwen4"),
            _session("p4", "pup", provider_id="openrouter", model="qwen4"),
            _session("r1", "reviewer", provider_id="openrouter", model="glm-pro"),
        ]
        snap = fp.build_fleet_snapshot(
            sessions=sessions, spend_guard=_healthy_guard(), now_epoch=NOW
        )
        quote = fp.build_fleet_quote(
            {"work_size": "feature"},
            snapshot=snap,
            pace=snap["pace"],
            now_epoch=NOW,
        )
        self.assertEqual(quote["recommended_action"], "queue")
        codes = {g["code"] for g in quote["guardrails_triggered"]}
        self.assertIn("active_agents_ceiling_exceeded", codes)
        self.assertIn("basalt_builder_queue_first", codes)
        self.assertIn("10-agent workstation ceiling", quote["rationale"])
        self.assertIn("Reviewer routing:", quote["sara_brief"]["markdown"])
        self.assertEqual(quote["sara_brief"]["reviewer_routing"]["deep_effort"], "medium")
        self.assertEqual(quote["sara_brief"]["reviewer_routing"]["deep_max_turns"], 25)
        metric_labels = [m["label"] for m in quote["dispatch_card"]["metrics"]]
        self.assertIn("Reviewer tiering", metric_labels)


if __name__ == "__main__":  # pragma: no cover
    unittest.main(verbosity=2)
