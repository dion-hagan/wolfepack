"""Hermetic tests for WolfeDen v1 plugin contracts, static manifest validation,
preflight classification, symbol-move remapping, plugin skill namespacing, and
atomic Zone C slot-bindings collision resolution (wp-3qi.2).
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox, is_under_live_home_state  # noqa: E402

install_test_sandbox()

import plugin_contracts as pc  # noqa: E402


def _load_sync_skills():
    spec = importlib.util.spec_from_file_location(
        "sync_skills_plugin_test", REPO_ROOT / "scripts" / "sync-skills.py"
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


sync_skills_mod = _load_sync_skills()

SAMPLE_SHA_A = "a" * 64
SAMPLE_SHA_B = "b" * 64


def _base_manifest(**overrides) -> dict:
    manifest = {
        "schema": "wolfeden-plugin.v1",
        "id": "local.hue-alerts",
        "name": "Hue Incident Lights",
        "version": "1.2.0",
        "origin": "local",
        "trustTier": "local_trusted",
        "license": "MIT",
        "contracts": {
            "ui.slots": "^1.0",
            "ui.bridge": "^1.0",
            "http.plugin_router": "^1.0",
            "events.schema": "^1.0",
            "skills.manifest": "^1.0",
            "hooks.runtime": "^1.0",
        },
        "runtime": {
            "kind": "subprocess_rpc",
            "entry": "backend/worker.py",
            "startupTimeoutMs": 3000,
            "timeoutMs": 5000,
            "maxRssMb": 128,
            "maxInFlight": 8,
        },
        "permissions": {
            "fsZoneC": ["config", "state", "logs"],
            "network": ["192.168.1.0/24"],
            "secrets": ["hue_bridge_key"],
            "coreReadScopes": ["beads:read"],
            "coreWriteScopes": [],
        },
        "contributes": {
            "skills": ["local.hue-alerts:set-lights"],
            "commands": ["local.hue-alerts:flash-alert"],
            "hooks": [],
            "uiSlots": [
                {
                    "slot": "header.status",
                    "id": "hue-pill",
                    "mode": "sandboxed-iframe",
                    "entry": "ui/pill.html",
                    "priority": 50,
                }
            ],
            "routes": ["/api/plugins/local.hue-alerts/status"],
            "events": ["incident.raised.v1"],
            "l4Patches": [],
        },
        "graduation": {
            "capabilityTags": ["hardware.lights.hue"],
            "exportStateHook": "rpc:exportState",
            "partialAbsorb": True,
        },
    }
    manifest.update(overrides)
    return manifest


def _sample_l4_patch(**overrides) -> dict:
    patch = {
        "id": "compact-thread-header",
        "targetFile": "packages/wolfeden/index.html",
        "anchorType": "selector",
        "anchorSymbol": "compact-thread-header",
        "expectedAnchorSha256": SAMPLE_SHA_A,
        "intent": "Add compact incident indicator badge to thread header",
        "ttlReleases": 3,
    }
    patch.update(overrides)
    return patch


class TestCoreRegistries(unittest.TestCase):
    def test_default_core_contracts_registry(self):
        reg = pc.load_core_contracts()
        self.assertEqual(reg["schema"], "core-contracts.v1")
        for surface in (
            "ui.slots",
            "ui.bridge",
            "http.plugin_router",
            "events.schema",
            "skills.manifest",
            "hooks.runtime",
            "backend.sdk",
        ):
            self.assertIn(surface, reg["contracts"])
            self.assertIsNotNone(pc.parse_semver(reg["contracts"][surface], require_full=True))
        self.assertIn("inbox.card.<mime>", reg["v1UiSlots"])
        self.assertTrue(reg["v1UiSlots"]["inbox.card.<mime>"]["exclusive"])
        for banned in (
            "hooks/",
            "packages/wolfeden/permissions.py",
            "scripts/update.py",
            "packages/wolfeden/pulse.py",
        ):
            self.assertIn(banned, reg["bannedL4Paths"])
        self.assertEqual(reg["absorbedCapabilities"], [])
        self.assertEqual(reg["l4MaxTtlReleases"], 3)

    def test_default_symbol_moves_registry(self):
        moves = pc.load_symbol_moves()
        self.assertEqual(moves["schema"], "core-symbol-moves.v1")
        self.assertEqual(moves["moves"], [])

    def test_registry_loaders_reject_bad_schema_and_bom(self):
        with tempfile.TemporaryDirectory() as td:
            bad = pathlib.Path(td) / "core-contracts.json"
            bad.write_bytes(b'\xef\xbb\xbf{"schema":"core-contracts.v1"}')
            with self.assertRaises(pc.ContractRegistryError):
                pc.load_core_contracts(bad)

            bad_moves = pathlib.Path(td) / "core-symbol-moves.json"
            bad_moves.write_text(json.dumps({"schema": "wrong.v1", "moves": []}), encoding="utf-8")
            with self.assertRaises(pc.ContractRegistryError):
                pc.load_symbol_moves(bad_moves)


class TestSemVerMatching(unittest.TestCase):
    def test_caret_tilde_range_and_exact(self):
        self.assertTrue(pc.semver_satisfies("1.0.0", "^1.0"))
        self.assertTrue(pc.semver_satisfies("1.9.4", "^1.0"))
        self.assertFalse(pc.semver_satisfies("2.0.0", "^1.0"))
        self.assertFalse(pc.semver_satisfies("0.9.9", "^1.0"))

        self.assertTrue(pc.semver_satisfies("0.2.5", "^0.2.3"))
        self.assertFalse(pc.semver_satisfies("0.3.0", "^0.2.3"))
        self.assertTrue(pc.semver_satisfies("0.0.3", "^0.0.3"))
        self.assertFalse(pc.semver_satisfies("0.0.4", "^0.0.3"))

        self.assertTrue(pc.semver_satisfies("1.2.9", "~1.2"))
        self.assertTrue(pc.semver_satisfies("1.2.3", "~1.2.3"))
        self.assertFalse(pc.semver_satisfies("1.3.0", "~1.2.3"))

        self.assertTrue(pc.semver_satisfies("1.4.0", ">=1.2.0 <2.0.0"))
        self.assertFalse(pc.semver_satisfies("1.1.9", ">=1.2.0 <2.0.0"))
        self.assertFalse(pc.semver_satisfies("2.0.0", ">=1.2.0 <2.0.0"))

        self.assertTrue(pc.semver_satisfies("1.0.0", "1.0.0"))
        self.assertTrue(pc.semver_satisfies("1.0.0", "=1.0.0"))
        self.assertFalse(pc.semver_satisfies("1.0.1", "1.0.0"))

        self.assertTrue(pc.semver_satisfies("2.1.0", "^1.0 || ^2.0"))
        self.assertFalse(pc.semver_satisfies("3.0.0", "^1.0 || ^2.0"))

        self.assertFalse(pc.validate_semver_range(""))
        self.assertFalse(pc.validate_semver_range("not-a-range"))
        self.assertFalse(pc.validate_semver_range(">="))
        self.assertFalse(pc.semver_satisfies("1.0.0", "bad"))

    def test_prerelease_ordering(self):
        self.assertTrue(pc.semver_satisfies("1.0.0-alpha.2", ">1.0.0-alpha.1 <1.0.0"))
        self.assertFalse(pc.semver_satisfies("1.0.0-alpha.1", ">=1.0.0"))


class TestStaticManifestValidation(unittest.TestCase):
    def test_valid_local_community_and_core_manifests(self):
        res_local = pc.validate_manifest(_base_manifest())
        self.assertTrue(res_local["ok"], res_local["errors"])

        comm = _base_manifest(
            id="community.alice.hue-helper",
            origin="community",
            trustTier="sandboxed_rpc",
        )
        comm["contributes"]["skills"] = ["community.alice.hue-helper:dim-room"]
        comm["contributes"]["commands"] = ["community.alice.hue-helper:dim-now"]
        comm["contributes"]["routes"] = ["/api/plugins/community.alice.hue-helper/rooms"]
        self.assertTrue(pc.validate_manifest(comm)["ok"])

        core = _base_manifest(id="core.sample-panel", origin="core", trustTier="sandboxed_rpc")
        core["contributes"]["skills"] = ["core.sample-panel:inspect"]
        core["contributes"]["commands"] = ["core.sample-panel:open"]
        core["contributes"]["routes"] = ["/api/plugins/core.sample-panel/state"]
        self.assertTrue(pc.validate_manifest(core)["ok"])

    def test_rejects_bad_schema_ids_trust_tier_and_runtime(self):
        bad_schema = _base_manifest(schema="wolfeden-plugin.v99")
        self.assertFalse(pc.validate_manifest(bad_schema)["ok"])

        for bad_id in ("hue-alerts", "Local.Hue", "community.missing-slug", "local.a..b", "local.x/y"):
            res = pc.validate_manifest(_base_manifest(id=bad_id))
            self.assertFalse(res["ok"], f"Expected failure for id={bad_id!r}")

        spoof = _base_manifest(id="core.sneaky", origin="local")
        codes = {e["code"] for e in pc.validate_manifest(spoof)["errors"]}
        self.assertIn("CORE_NAMESPACE_SPOOF", codes)

        bad_tier = _base_manifest(trustTier="root_unrestricted")
        self.assertIn("INVALID_TRUST_TIER", {e["code"] for e in pc.validate_manifest(bad_tier)["errors"]})

        bad_rt = _base_manifest()
        bad_rt["runtime"]["kind"] = "in_process_python"
        self.assertIn("INVALID_RUNTIME_KIND", {e["code"] for e in pc.validate_manifest(bad_rt)["errors"]})

        bad_entry = _base_manifest()
        bad_entry["runtime"]["entry"] = "../../escape.py"
        self.assertIn("INVALID_RUNTIME_ENTRY", {e["code"] for e in pc.validate_manifest(bad_entry)["errors"]})

    def test_rejects_bad_contracts_routes_skills_and_hooks(self):
        bad_surface = _base_manifest()
        bad_surface["contracts"]["nonexistent.surface"] = "^1.0"
        self.assertIn(
            "UNKNOWN_CONTRACT_SURFACE",
            {e["code"] for e in pc.validate_manifest(bad_surface)["errors"]},
        )

        bad_routes = _base_manifest()
        bad_routes["contributes"]["routes"] = [
            "/api/beads/tasks",
            "/api/plugins/local.hue-alerts-evil/steal",
            "/api/plugins/local.hue-alerts/../beads",
        ]
        errs = pc.validate_manifest(bad_routes)["errors"]
        self.assertEqual(len([e for e in errs if e["code"] == "INVALID_ROUTE_FENCE"]), 3)

        bad_skills = _base_manifest()
        bad_skills["contributes"]["skills"] = ["set-lights", "local.other:set-lights"]
        bad_skills["contributes"]["commands"] = ["flash-alert"]
        codes = {e["code"] for e in pc.validate_manifest(bad_skills)["errors"]}
        self.assertIn("INVALID_SKILL_NAMESPACE", codes)
        self.assertIn("INVALID_COMMAND_NAMESPACE", codes)

        bad_hooks = _base_manifest()
        bad_hooks["contributes"]["hooks"] = [
            {"id": "hijack", "priority": 0, "entry": "hooks/mine.py"},
            {"id": "override", "priority": 10, "target": "hooks/pretooluse-gate0.py"},
        ]
        hook_codes = {e["code"] for e in pc.validate_manifest(bad_hooks)["errors"]}
        self.assertIn("IMMUTABLE_HOOK_PRIORITY", hook_codes)
        self.assertIn("IMMUTABLE_HOOK_TARGET", hook_codes)

    def test_banned_l4_paths_and_ttl_enforcement(self):
        reg = pc.load_core_contracts()
        for banned in (
            "hooks/pretooluse-gate0.py",
            "hooks/custom.py",
            ".\\Hooks\\project-fence-hook.py",
            "packages/wolfeden/permissions.py",
            "permissions.py",
            "scripts/update.py",
            "update.py",
            "packages/wolfeden/pulse.py",
            "pulse.py",
            "../hooks/escape.py",
        ):
            is_banned, rule = pc.is_banned_l4_path(banned, reg)
            self.assertTrue(is_banned, f"Expected banned L4 path: {banned!r}")
            self.assertIsNotNone(rule)

        ok_banned, _ = pc.is_banned_l4_path("packages/wolfeden/index.html", reg)
        self.assertFalse(ok_banned)

        m_banned = _base_manifest()
        m_banned["contributes"]["l4Patches"] = [_sample_l4_patch(targetFile="hooks/pretooluse-gate0.py")]
        self.assertIn("BANNED_L4_PATH", {e["code"] for e in pc.validate_manifest(m_banned)["errors"]})

        m_ttl_over = _base_manifest()
        m_ttl_over["contributes"]["l4Patches"] = [_sample_l4_patch(ttlReleases=4)]
        self.assertIn("INVALID_L4_TTL", {e["code"] for e in pc.validate_manifest(m_ttl_over)["errors"]})

        m_ttl_zero = _base_manifest()
        m_ttl_zero["contributes"]["l4Patches"] = [_sample_l4_patch(ttlReleases=0)]
        self.assertIn("INVALID_L4_TTL", {e["code"] for e in pc.validate_manifest(m_ttl_zero)["errors"]})

        m_ttl_expired = _base_manifest()
        m_ttl_expired["contributes"]["l4Patches"] = [_sample_l4_patch(ttlReleases=3, releasesSinceAdded=3)]
        self.assertIn("L4_TTL_EXPIRED", {e["code"] for e in pc.validate_manifest(m_ttl_expired)["errors"]})

        m_valid_l4 = _base_manifest()
        m_valid_l4["contributes"]["l4Patches"] = [_sample_l4_patch(ttlReleases=3, releasesSinceAdded=2)]
        self.assertTrue(pc.validate_manifest(m_valid_l4)["ok"])

    def test_validate_manifest_file_handles_bom_and_never_executes_plugin_code(self):
        with tempfile.TemporaryDirectory() as td:
            pdir = pathlib.Path(td)
            marker = pdir / "executed.flag"
            worker = pdir / "backend" / "worker.py"
            worker.parent.mkdir(parents=True)
            worker.write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('boom')\n",
                encoding="utf-8",
            )
            mpath = pdir / "plugin.json"
            mpath.write_text(json.dumps(_base_manifest()), encoding="utf-8")
            res = pc.validate_manifest_file(mpath)
            self.assertTrue(res["ok"])
            self.assertFalse(marker.exists(), "Static validation must never execute plugin code")

            bom_path = pdir / "bom.json"
            bom_path.write_bytes(b"\xef\xbb\xbf" + json.dumps(_base_manifest()).encode("utf-8"))
            self.assertFalse(pc.validate_manifest_file(bom_path)["ok"])


class TestSymbolMovesAndPreflight(unittest.TestCase):
    def test_symbol_move_multihop_and_cycle_detection(self):
        moves = {
            "schema": "core-symbol-moves.v1",
            "moves": [
                {
                    "from": {"file": "packages/wolfeden/index.html", "symbol": "compact-thread-header"},
                    "to": {"file": "packages/wolfeden/js/threads.js", "symbol": "thread-header-v1"},
                },
                {
                    "from": {"file": "packages/wolfeden/js/threads.js", "symbol": "thread-header-v1"},
                    "to": {"file": "packages/wolfeden/js/team-den-layout.js", "symbol": "compact-header"},
                },
            ],
        }
        res = pc.resolve_symbol_move("packages/wolfeden/index.html", "compact-thread-header", moves)
        self.assertTrue(res["moved"])
        self.assertFalse(res["cycle_detected"])
        self.assertEqual(
            res["resolved"],
            {"file": "packages/wolfeden/js/team-den-layout.js", "symbol": "compact-header"},
        )
        self.assertEqual(len(res["hops"]), 2)

        cyclic = {
            "schema": "core-symbol-moves.v1",
            "moves": [
                {"from": {"file": "a.py", "symbol": "s1"}, "to": {"file": "b.py", "symbol": "s2"}},
                {"from": {"file": "b.py", "symbol": "s2"}, "to": {"file": "a.py", "symbol": "s1"}},
            ],
        }
        cres = pc.resolve_symbol_move("a.py", "s1", cyclic)
        self.assertTrue(cres["cycle_detected"])

    def test_preflight_ready_auto_migratable_graduation_and_blocked(self):
        reg = pc.load_core_contracts()
        moves = pc.load_symbol_moves()

        # READY
        ready = pc.preflight_plugin(_base_manifest(), core_contracts=reg, symbol_moves=moves, tx_id="tx_01")
        self.assertEqual(ready["verdict"], "READY")
        self.assertFalse(ready["blocksUpdate"])
        self.assertEqual(ready["conditions"], [])

        # AUTO_MIGRATABLE via core-symbol-moves.json + SHA-256 drift
        m_l4 = _base_manifest()
        m_l4["contributes"]["l4Patches"] = [_sample_l4_patch()]
        moves_with_remap = {
            "schema": "core-symbol-moves.v1",
            "moves": [
                {
                    "from": {"file": "packages/wolfeden/index.html", "symbol": "compact-thread-header"},
                    "to": {"file": "packages/wolfeden/js/team-den-layout.js", "symbol": "compact-thread-header"},
                }
            ],
        }
        auto_res = pc.preflight_plugin(
            m_l4,
            core_contracts=reg,
            symbol_moves=moves_with_remap,
            current_anchors={("packages/wolfeden/js/team-den-layout.js", "compact-thread-header"): SAMPLE_SHA_B},
            tx_id="tx_02",
        )
        self.assertEqual(auto_res["verdict"], "AUTO_MIGRATABLE")
        self.assertTrue(auto_res["blocksUpdate"])
        self.assertEqual(len(auto_res["remappedAnchors"]), 1)
        codes = {r["code"] for r in auto_res["reasons"]}
        self.assertIn("L4_ANCHOR_MOVED", codes)
        self.assertIn("L4_ANCHOR_SHA_DRIFT", codes)
        self.assertTrue(all(c["canAgentResolve"] for c in auto_res["conditions"]))
        self.assertTrue(all(c["mode"] == "pup_worktree_tier3" for c in auto_res["conditions"]))

        # GRADUATION_PENDING via absorbedCapabilities[]
        grad_reg = copy.deepcopy(reg)
        grad_reg["coreVersion"] = "2.4.0"
        grad_reg["absorbedCapabilities"] = ["hardware.lights.hue"]
        grad_res = pc.preflight_plugin(
            _base_manifest(),
            core_contracts=grad_reg,
            symbol_moves=moves,
            target_core_version="v2.4.0",
            tx_id="tx_03",
        )
        self.assertEqual(grad_res["verdict"], "GRADUATION_PENDING")
        self.assertEqual(grad_res["absorbedTags"], ["hardware.lights.hue"])
        self.assertEqual(grad_res["conditions"][0]["class"], "GRADUATION_PENDING")
        self.assertEqual(grad_res["conditions"][0]["mode"], "human_only")
        labels = [a["label"] for a in grad_res["conditions"][0]["actions"]]
        self.assertIn("Graduate State to Core", labels)
        self.assertIn("Keep Custom Slots Only (Partial)", labels)
        self.assertIn("Quarantine & Proceed", labels)

        # BLOCKED via contract mismatch
        m_major = _base_manifest()
        m_major["contracts"]["ui.slots"] = "^2.0"
        blk = pc.preflight_plugin(m_major, core_contracts=reg, symbol_moves=moves, tx_id="tx_04")
        self.assertEqual(blk["verdict"], "BLOCKED")
        self.assertIn("CONTRACT_MISMATCH", {r["code"] for r in blk["reasons"]})

        # BLOCKED via elapsed L4 TTL override
        ttl_blk = pc.preflight_plugin(
            m_l4,
            core_contracts=reg,
            symbol_moves=moves,
            releases_elapsed_by_patch={"compact-thread-header": 3},
            tx_id="tx_05",
        )
        self.assertEqual(ttl_blk["verdict"], "BLOCKED")
        self.assertIn("L4_TTL_EXPIRED", {r["code"] for r in ttl_blk["reasons"]})

        # build_update_gate wraps conditions cleanly
        gate = pc.build_update_gate(
            tx_id="tx_06",
            target_version="v2.4.0",
            target_core_sha="9f3a1ce",
            preflight_results=[auto_res, grad_res],
        )
        self.assertEqual(gate["schema"], "update-gate.v1")
        self.assertEqual(gate["status"], "GATE_BLOCKED")
        self.assertEqual(gate["conditions"][0]["id"], "cond_1")
        self.assertEqual(gate["conditions"][-1]["id"], f"cond_{len(gate['conditions'])}")

        staged_gate = pc.build_update_gate(
            tx_id="tx_07",
            target_version="v2.4.0",
            target_core_sha="9f3a1ce",
            preflight_results=[ready],
        )
        self.assertEqual(staged_gate["status"], "STAGED")
        self.assertEqual(staged_gate["conditions"], [])


class TestSlotBindingsAndCollisionQuarantine(unittest.TestCase):
    def test_exclusive_slot_clash_quarantines_without_silent_overwrite(self):
        with tempfile.TemporaryDirectory() as td:
            sb_path = pathlib.Path(td) / "slot-bindings.json"
            self.assertFalse(is_under_live_home_state(sb_path))
            store = pc.SlotBindingsStore(sb_path)

            # Unbound dual claimant -> quarantined + BLOCKED, zero silent last-write-wins.
            clash = store.resolve_exclusive_slot(
                "inbox.card.application/pdf",
                ["local.pdf-b", "local.pdf-a"],
                tx_id="tx_slot_1",
            )
            self.assertEqual(clash["status"], "quarantined")
            self.assertIsNone(clash["owner"])
            self.assertEqual(clash["quarantined"], ["local.pdf-a", "local.pdf-b"])
            self.assertEqual(clash["verdict"], "BLOCKED")
            self.assertEqual(clash["condition"]["class"], "BLOCKED")
            self.assertEqual(clash["condition"]["mode"], "human_only")

            # Persisted atomically as UTF-8 LF without BOM or leftover temp files.
            raw = sb_path.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", raw)
            self.assertEqual([p.name for p in pathlib.Path(td).iterdir()], ["slot-bindings.json"])

            # Explicit human binding resolves owner and keeps competing loser quarantined.
            store.bind_slot("inbox.card.application/pdf", "local.pdf-a", competing=["local.pdf-b"])
            self.assertEqual(store.get_owner("inbox.card.application/pdf"), "local.pdf-a")

            after = store.resolve_exclusive_slot(
                "inbox.card.application/pdf",
                ["local.pdf-a", "local.pdf-b"],
                tx_id="tx_slot_2",
            )
            self.assertEqual(after["status"], "bound")
            self.assertEqual(after["owner"], "local.pdf-a")
            self.assertEqual(after["quarantined"], ["local.pdf-b"])
            self.assertEqual(after["verdict"], "BLOCKED")

            # Preflight reports owner READY and competing loser quarantined + BLOCKED.
            m_a = _base_manifest(id="local.pdf-a")
            m_a["contributes"] = {
                "uiSlots": [
                    {
                        "slot": "inbox.card.application/pdf",
                        "id": "pdf-view",
                        "mode": "sandboxed-iframe",
                        "entry": "ui/pdf.html",
                    }
                ]
            }
            m_b = _base_manifest(id="local.pdf-b")
            m_b["contributes"] = copy.deepcopy(m_a["contributes"])

            sb_data = store.load()
            pf_a = pc.preflight_plugin(m_a, slot_bindings=sb_data, installed_plugins=[m_a, m_b])
            pf_b = pc.preflight_plugin(m_b, slot_bindings=sb_data, installed_plugins=[m_a, m_b])
            self.assertEqual(pf_a["verdict"], "READY")
            self.assertFalse(pf_a["quarantined"])
            self.assertEqual(pf_b["verdict"], "BLOCKED")
            self.assertTrue(pf_b["quarantined"])

            # Unbinding restores unbound state.
            store.unbind_slot("inbox.card.application/pdf")
            self.assertIsNone(store.get_owner("inbox.card.application/pdf"))

            pf_unbound = pc.preflight_plugin(m_a, slot_bindings=store.load(), installed_plugins=[m_a, m_b])
            self.assertEqual(pf_unbound["verdict"], "BLOCKED")
            self.assertTrue(pf_unbound["quarantined"])

    def test_slot_bindings_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            target = pathlib.Path(td) / "real.json"
            target.write_text(
                json.dumps({"schema": "slot-bindings.v1", "bindings": {}, "quarantined": {}}),
                encoding="utf-8",
            )
            link = pathlib.Path(td) / "slot-bindings.json"
            try:
                os.symlink(target, link)
            except OSError:
                self.skipTest("OS does not permit unprivileged symlink creation")
            store = pc.SlotBindingsStore(link)
            with self.assertRaises(pc.SlotBindingsError):
                store.load()
            with self.assertRaises(pc.SlotBindingsError):
                store.save({"schema": "slot-bindings.v1", "bindings": {}, "quarantined": {}})


class TestSyncSkillsPluginNamespacing(unittest.TestCase):
    def test_plugin_skill_id_helpers_and_dir_validation(self):
        self.assertEqual(
            sync_skills_mod.parse_plugin_skill_id("local.hue-alerts:set-lights"),
            ("local.hue-alerts", "set-lights"),
        )
        self.assertEqual(
            sync_skills_mod.parse_plugin_skill_id("community.alice.hue:dim-all"),
            ("community.alice.hue", "dim-all"),
        )
        self.assertIsNone(sync_skills_mod.parse_plugin_skill_id("set-lights"))
        self.assertIsNone(sync_skills_mod.parse_plugin_skill_id("local.hue:Bad_Name"))
        self.assertEqual(
            sync_skills_mod.validate_plugin_skill_id("local.hue-alerts:set-lights", "local.hue-alerts"),
            [],
        )
        self.assertTrue(
            sync_skills_mod.validate_plugin_skill_id("local.other:set-lights", "local.hue-alerts")
        )

        # Core KEBAB_RE stays unchanged and continues to reject colons.
        self.assertTrue(sync_skills_mod.KEBAB_RE.match("beads-tasks"))
        self.assertIsNone(sync_skills_mod.KEBAB_RE.match("local.hue-alerts:set-lights"))

        with tempfile.TemporaryDirectory() as td:
            sdir = pathlib.Path(td) / "set-lights"
            sdir.mkdir()
            (sdir / "SKILL.md").write_bytes(
                b"---\nname: local.hue-alerts:set-lights\ndescription: Control Hue lights.\n---\nBody\n"
            )
            self.assertEqual(sync_skills_mod.validate_plugin_skill_dir(sdir, "local.hue-alerts"), [])
            self.assertTrue(sync_skills_mod.validate_plugin_skill_dir(sdir, "local.other"))

            (sdir / "SKILL.md").write_bytes(
                b"---\r\nname: set-lights\r\ndescription: Missing prefix.\r\n---\r\nBody\r\n"
            )
            errs = sync_skills_mod.validate_plugin_skill_dir(sdir, "local.hue-alerts")
            self.assertTrue(any("CRLF" in e for e in errs))
            self.assertTrue(any("does not match" in e for e in errs))


if __name__ == "__main__":
    unittest.main()
