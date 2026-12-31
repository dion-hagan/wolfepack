"""Hermetic tests for WolfeDen Wave 3 plugin contract expansion (wp-3qi.15):
computeProviders, guideSections, onboardingSteps, trayItems, and mobileCards.
"""

from __future__ import annotations

import copy
import json
import pathlib
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = REPO_ROOT / "packages" / "wolfeden"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))

from tests._isolation import install_test_sandbox  # noqa: E402

install_test_sandbox()

import plugin_contracts as pc  # noqa: E402

WAVE3_CONTRACTS = {
    "compute.provider": "^1.0.0",
    "ui.guide_extensions": "^1.0.0",
    "ui.companion_cards": "^1.0.0",
}

# Surfaces + versions that existed before Wave 3 and must survive untouched.
LEGACY_CONTRACT_SURFACES = {
    "ui.slots": "1.0.0",
    "ui.bridge": "1.0.0",
    "ui.themes": "1.0.0",
    "http.plugin_router": "1.0.0",
    "events.schema": "1.1.0",
    "skills.manifest": "1.0.0",
    "hooks.runtime": "1.0.0",
    "backend.sdk": "1.0.0",
    "ui.chat_cards": "1.0.0",
    "schedules.declarative": "1.0.0",
    "notifier.v1": "1.0.0",
    "ui.saved_views": "1.0.0",
    "ui.cockpit_widgets": "1.0.0",
    "ui.composer_actions": "1.0.0",
    "ui.personas": "1.0.0",
}

WAVE3_CONTRACT_SURFACES = {
    "compute.provider": "1.0.0",
    "ui.guide_extensions": "1.0.0",
    "ui.companion_cards": "1.0.0",
}

WAVE3_SLOT_NAMES = (
    "compute.provider",
    "guide.section",
    "onboarding.steps",
    "desktop.trayItem",
    "mobile.card",
)


def _base_manifest(
    *,
    runtime_kind: str = "subprocess_rpc",
    contracts: dict | None = None,
    contributes: dict | None = None,
) -> dict:
    runtime: dict = {"kind": runtime_kind}
    if runtime_kind == "subprocess_rpc":
        runtime["entry"] = "worker.py"
    return {
        "schema": pc.MANIFEST_SCHEMA,
        "id": "local.wave-three-demo",
        "name": "Wave 3 Demo",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": dict(contracts) if contracts is not None else dict(WAVE3_CONTRACTS),
        "runtime": runtime,
        "contributes": contributes if contributes is not None else {},
    }


def _valid_compute_provider(**overrides) -> dict:
    provider = {
        "id": "rtx-5090-local",
        "label": "RTX 5090 Local Engine",
        "transport": "http",
        "baseUrlPolicy": "localhost_only",
        "capabilities": ["build", "review"],
        "maxConcurrency": 2,
        "healthCheckRpc": "rpc:compute.health",
    }
    provider.update(overrides)
    return provider


def _valid_guide_section(**overrides) -> dict:
    section = {
        "id": "glossary-beads",
        "title": "Beads Glossary",
        "section": "glossary",
        "order": 100,
        "summary": "What beads, epics and DAG edges mean.",
        "markdown": "# Beads\n\nA bead is a unit of tracked work.\n",
    }
    section.update(overrides)
    return section


def _valid_guide_section_entry(**overrides) -> dict:
    section = {
        "id": "faq-guide",
        "title": "FAQ",
        "section": "faq",
        "entry": "docs/faq.md",
    }
    section.update(overrides)
    return section


def _valid_onboarding_step(**overrides) -> dict:
    step = {
        "id": "first-bead",
        "title": "Open your first bead",
        "description": "Claim a ready bead from the cockpit board.",
        "order": 10,
        "actionLabel": "Open board",
        "actionHref": "/beads",
    }
    step.update(overrides)
    return step


def _valid_tray_item(**overrides) -> dict:
    item = {
        "id": "den-tray-toggle",
        "label": "WolfeDen",
        "actionKind": "open_path",
        "order": 100,
        "openPath": "/den",
    }
    item.update(overrides)
    return item


def _valid_rpc_tray_item(**overrides) -> dict:
    item = {
        "id": "tray-sync",
        "label": "Sync Now",
        "actionKind": "rpc",
        "order": 50,
        "rpcMethod": "rpc:den.sync",
    }
    item.update(overrides)
    return item


def _valid_mobile_card(**overrides) -> dict:
    card = {
        "id": "fleet-status",
        "title": "Fleet Status",
        "entry": "ui/fleet-status.html",
        "priority": 100,
        "refreshSec": 60,
        "slot": "mobile.card",
    }
    card.update(overrides)
    return card


def _error_codes(result: dict) -> set[str]:
    return {e["code"] for e in result["errors"]}


def _missing_contract_fields(result: dict) -> set[str]:
    return {
        e["field"]
        for e in result["errors"]
        if e["code"] == "MISSING_REQUIRED_CONTRACT"
    }


class TestWave3CoreContracts(unittest.TestCase):
    def test_additive_surfaces_and_existing_versions_preserved(self) -> None:
        reg = pc.load_core_contracts()
        contracts = reg["contracts"]
        for surface, ver in LEGACY_CONTRACT_SURFACES.items():
            self.assertEqual(contracts.get(surface), ver, f"surface {surface}")
        for surface, ver in WAVE3_CONTRACT_SURFACES.items():
            self.assertEqual(contracts.get(surface), ver, f"surface {surface}")

    def test_wave3_slots_registered_non_exclusive(self) -> None:
        reg = pc.load_core_contracts()
        expected_spec = {
            "exclusive": False,
            "maxOwners": None,
            "backingModule": "js/plugin-slots.js",
        }
        for slot_name in WAVE3_SLOT_NAMES:
            pat, spec = pc.match_v1_ui_slot(slot_name, reg)
            self.assertEqual(pat, slot_name, f"slot {slot_name}")
            self.assertEqual(spec, expected_spec, f"slot {slot_name}")

    def test_legacy_slots_untouched(self) -> None:
        reg = pc.load_core_contracts()
        pat, spec = pc.match_v1_ui_slot("inbox.card.text/html", reg)
        self.assertEqual(pat, "inbox.card.<mime>")
        self.assertTrue(spec["exclusive"])
        for slot_name in ("thread.card", "cockpit.widget", "composer.action", "command.palette"):
            pat2, spec2 = pc.match_v1_ui_slot(slot_name, reg)
            self.assertEqual(pat2, slot_name)
            self.assertFalse(spec2["exclusive"])

    def test_wave3_slots_usable_via_ui_slots_contribution(self) -> None:
        manifest = _base_manifest(
            runtime_kind="subprocess_rpc",
            contributes={
                "uiSlots": [
                    {
                        "slot": "mobile.card",
                        "id": "fleet-card",
                        "mode": "sandboxed-iframe",
                        "entry": "ui/fleet.html",
                    },
                    {
                        "slot": "desktop.trayItem",
                        "id": "den-tray",
                        "mode": "sandboxed-iframe",
                        "entry": "ui/tray.html",
                    },
                ]
            },
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])


class TestWave3ComputeProviders(unittest.TestCase):
    def test_valid_full_and_minimal_provider_preflight_ready(self) -> None:
        minimal = {
            "id": "m4_pro",
            "label": "M4 Pro Remote",
            "transport": "quic",
            "capabilities": ["chat"],
            "healthCheckRpc": "rpc:compute.health",
        }
        manifest = _base_manifest(
            contributes={"computeProviders": [minimal, _valid_compute_provider()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "READY")
        self.assertFalse(pf["blocksUpdate"])

    def test_empty_list_allowed_and_max_limit_enforced(self) -> None:
        res_empty = pc.validate_manifest(_base_manifest(contributes={"computeProviders": []}))
        self.assertTrue(res_empty["ok"], res_empty["errors"])

        too_many = [
            _valid_compute_provider(id=f"engine-{i:02d}")
            for i in range(pc.MAX_COMPUTE_PROVIDERS_PER_PLUGIN + 1)
        ]
        res_many = pc.validate_manifest(_base_manifest(contributes={"computeProviders": too_many}))
        self.assertFalse(res_many["ok"])
        self.assertIn("TOO_MANY_COMPUTE_PROVIDERS", _error_codes(res_many))

    def test_non_list_non_object_duplicate_and_bad_id(self) -> None:
        self.assertIn(
            "INVALID_COMPUTE_PROVIDERS",
            _error_codes(pc.validate_manifest(_base_manifest(contributes={"computeProviders": {}}))),
        )
        manifest = _base_manifest(
            contributes={
                "computeProviders": [
                    "bad",
                    _valid_compute_provider(id="Bad ID"),
                    _valid_compute_provider(id="dup-engine"),
                    _valid_compute_provider(id="dup-engine"),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {"INVALID_COMPUTE_PROVIDER", "INVALID_COMPUTE_PROVIDER_ID", "DUPLICATE_COMPUTE_PROVIDER_ID"}.issubset(codes),
            codes,
        )

    def test_declarative_runtime_rejected(self) -> None:
        manifest = _base_manifest(
            runtime_kind="declarative",
            contributes={"computeProviders": [_valid_compute_provider()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertFalse(res["ok"])
        fields = {
            e["field"]
            for e in res["errors"]
            if e["code"] == "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED"
        }
        self.assertEqual(fields, {"contributes.computeProviders"})
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "BLOCKED")

    def test_missing_compute_provider_contract_rejected(self) -> None:
        manifest = _base_manifest(
            contracts={"ui.guide_extensions": "^1.0.0", "ui.companion_cards": "^1.0.0"},
            contributes={"computeProviders": [_valid_compute_provider()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertFalse(res["ok"])
        self.assertEqual(_missing_contract_fields(res), {"contracts.compute.provider"})

    def test_transport_policy_and_capability_allowlists(self) -> None:
        manifest = _base_manifest(
            contributes={
                "computeProviders": [
                    _valid_compute_provider(id="bad-transport", transport="grpc"),
                    _valid_compute_provider(id="bad-policy", baseUrlPolicy="public_any"),
                    _valid_compute_provider(id="bad-caps", capabilities=[]),
                    _valid_compute_provider(id="dup-caps", capabilities=["build", "build"]),
                    _valid_compute_provider(id="unknown-cap", capabilities=["deploy"]),
                    _valid_compute_provider(id="nonstr-cap", capabilities=["build", ["review"]]),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {
                "INVALID_COMPUTE_PROVIDER_TRANSPORT",
                "INVALID_COMPUTE_PROVIDER_BASE_URL_POLICY",
                "INVALID_COMPUTE_PROVIDER_CAPABILITIES",
                "DUPLICATE_COMPUTE_PROVIDER_CAPABILITY",
            }.issubset(codes),
            codes,
        )

        ok_manifest = _base_manifest(
            contributes={
                "computeProviders": [
                    _valid_compute_provider(id=f"ok-{t}", transport=t)
                    for t in ("http", "quic", "stdio")
                ]
                + [
                    _valid_compute_provider(id=f"policy-{i}", baseUrlPolicy=p)
                    for i, p in enumerate(("localhost_only", "lan_private", "https_only"))
                ]
            }
        )
        res_ok = pc.validate_manifest(ok_manifest)
        self.assertTrue(res_ok["ok"], res_ok["errors"])

    def test_concurrency_and_health_rpc_bounds(self) -> None:
        manifest = _base_manifest(
            contributes={
                "computeProviders": [
                    _valid_compute_provider(id="bool-conc", maxConcurrency=True),
                    _valid_compute_provider(id="zero-conc", maxConcurrency=0),
                    _valid_compute_provider(id="big-conc", maxConcurrency=17),
                    _valid_compute_provider(id="str-conc", maxConcurrency="2"),
                    _valid_compute_provider(id="short-rpc", healthCheckRpc="rpc:"),
                    _valid_compute_provider(id="url-rpc", healthCheckRpc="http://127.0.0.1:8085/health"),
                    _valid_compute_provider(id="long-rpc", healthCheckRpc="rpc:" + "a" * 77),
                    _valid_compute_provider(id="list-rpc", healthCheckRpc=["rpc:x"]),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {
                "INVALID_COMPUTE_PROVIDER_MAX_CONCURRENCY",
                "INVALID_COMPUTE_PROVIDER_HEALTH_CHECK_RPC",
            }.issubset(codes),
            codes,
        )

        ok_manifest = _base_manifest(
            contributes={
                "computeProviders": [
                    _valid_compute_provider(id="conc-min", maxConcurrency=1),
                    _valid_compute_provider(id="conc-max", maxConcurrency=16),
                    _valid_compute_provider(id="rpc-min", healthCheckRpc="rpc:a"),
                    _valid_compute_provider(id="rpc-max", healthCheckRpc="rpc:" + "a" * 76),
                ]
            }
        )
        res_ok = pc.validate_manifest(ok_manifest)
        self.assertTrue(res_ok["ok"], res_ok["errors"])

    def test_label_bounds(self) -> None:
        manifest = _base_manifest(
            contributes={
                "computeProviders": [
                    _valid_compute_provider(id="html-label", label="<script>x</script>"),
                    _valid_compute_provider(id="long-label", label="x" * 61),
                    _valid_compute_provider(id="empty-label", label="   "),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertIn("INVALID_COMPUTE_PROVIDER_LABEL", codes)


class TestWave3GuideSections(unittest.TestCase):
    def test_valid_sections_ready_on_both_runtimes(self) -> None:
        for rk in ("declarative", "subprocess_rpc"):
            manifest = _base_manifest(
                runtime_kind=rk,
                contributes={
                    "guideSections": [_valid_guide_section(), _valid_guide_section_entry()],
                },
            )
            res = pc.validate_manifest(manifest)
            self.assertTrue(res["ok"], f"{rk}: {res['errors']}")
            pf = pc.preflight_plugin(manifest)
            self.assertEqual(pf["verdict"], "READY", f"{rk}: {pf['reasons']}")

    def test_minimal_section_requires_markdown_or_entry(self) -> None:
        res = pc.validate_manifest(
            _base_manifest(contributes={"guideSections": [{"id": "no-content", "title": "Nope"}]})
        )
        self.assertIn("INVALID_GUIDE_SECTION_CONTENT", _error_codes(res))

        ok_md = _base_manifest(
            contributes={"guideSections": [_valid_guide_section(markdown="Body only.")]}
        )
        ok_entry = _base_manifest(contributes={"guideSections": [_valid_guide_section_entry()]})
        self.assertTrue(pc.validate_manifest(ok_md)["ok"])
        self.assertTrue(pc.validate_manifest(ok_entry)["ok"])

    def test_empty_list_allowed_and_max_limit_enforced(self) -> None:
        self.assertTrue(pc.validate_manifest(_base_manifest(contributes={"guideSections": []}))["ok"])
        too_many = [
            _valid_guide_section(id=f"section-{i:02d}")
            for i in range(pc.MAX_GUIDE_SECTIONS_PER_PLUGIN + 1)
        ]
        res = pc.validate_manifest(_base_manifest(contributes={"guideSections": too_many}))
        self.assertIn("TOO_MANY_GUIDE_SECTIONS", _error_codes(res))

    def test_non_list_non_object_duplicate_and_bad_id(self) -> None:
        self.assertIn(
            "INVALID_GUIDE_SECTIONS",
            _error_codes(pc.validate_manifest(_base_manifest(contributes={"guideSections": {}}))),
        )
        manifest = _base_manifest(
            contributes={
                "guideSections": [
                    "bad",
                    _valid_guide_section(id="Bad_Section"),
                    _valid_guide_section(id="dup-section"),
                    _valid_guide_section(id="dup-section"),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {"INVALID_GUIDE_SECTION", "INVALID_GUIDE_SECTION_ID", "DUPLICATE_GUIDE_SECTION_ID"}.issubset(codes),
            codes,
        )

    def test_section_kind_order_title_summary_bounds(self) -> None:
        manifest = _base_manifest(
            contributes={
                "guideSections": [
                    _valid_guide_section(
                        id="bad-fields",
                        title="<b>Bad</b>",
                        section="wiki",
                        order=True,
                        summary="s" * 241,
                    ),
                    _valid_guide_section(
                        id="bad-bounds",
                        title="x" * 81,
                        section={"k": "guide"},
                        order=-1,
                        summary="   ",
                    ),
                    _valid_guide_section(id="bad-order-max", order=10001),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {
                "INVALID_GUIDE_SECTION_TITLE",
                "INVALID_GUIDE_SECTION_KIND",
                "INVALID_GUIDE_SECTION_ORDER",
                "INVALID_GUIDE_SECTION_SUMMARY",
            }.issubset(codes),
            codes,
        )

        ok_manifest = _base_manifest(
            contributes={
                "guideSections": [
                    _valid_guide_section(id="sec-order-min", order=0),
                    _valid_guide_section(id="sec-order-max", order=10000, section="guide"),
                    _valid_guide_section(id="sec-faq", section="faq"),
                ]
            }
        )
        res_ok = pc.validate_manifest(ok_manifest)
        self.assertTrue(res_ok["ok"], res_ok["errors"])

    def test_markdown_rejects_html_nul_control_and_oversize(self) -> None:
        bad_markdown = [
            "<script>alert(1)</script>",
            "line\x00break",
            "carriage\rreturn",
            "x" * 16001,
            "   \n\t  ",
            ["list"],
            {"md": "# dict"},
        ]
        for md in bad_markdown:
            res = pc.validate_manifest(
                _base_manifest(
                    contributes={"guideSections": [_valid_guide_section(id="md-bad", markdown=md)]}
                )
            )
            self.assertIn("INVALID_GUIDE_SECTION_MARKDOWN", _error_codes(res), f"markdown={md!r}")

        ok_manifest = _base_manifest(
            contributes={
                "guideSections": [
                    _valid_guide_section(id="md-max", markdown="x" * 16000),
                    _valid_guide_section(id="md-newlines", markdown="# H\n\n- a\n- b\n"),
                ]
            }
        )
        res_ok = pc.validate_manifest(ok_manifest)
        self.assertTrue(res_ok["ok"], res_ok["errors"])

    def test_entry_md_path_traversal_scheme_and_extension_rejected(self) -> None:
        bad_entries = [
            "../secret.md",
            "docs/%2e%2e/secret.md",
            "docs/%2fsecret.md",
            "docs/%5csecret.md",
            "https://evil.example/x.md",
            "C:\\secret.md",
            "docs\\secret.md",
            "/absolute/path.md",
            "docs/x.html",
            "docs/x.md?query=1",
            "docs/x.md#frag",
            "docs/x.md\x00",
            "",
        ]
        for entry in bad_entries:
            res = pc.validate_manifest(
                _base_manifest(
                    contributes={"guideSections": [_valid_guide_section_entry(id="ent-bad", entry=entry)]}
                )
            )
            self.assertIn("INVALID_GUIDE_SECTION_ENTRY", _error_codes(res), f"entry={entry!r}")

        ok_manifest = _base_manifest(
            contributes={
                "guideSections": [
                    _valid_guide_section_entry(id="ent-ok", entry="docs/glossary.md"),
                    _valid_guide_section_entry(id="ent-ok-2", entry="docs/UPPER.MD"),
                ]
            }
        )
        res_ok = pc.validate_manifest(ok_manifest)
        self.assertTrue(res_ok["ok"], res_ok["errors"])

    def test_missing_guide_contract_rejected(self) -> None:
        manifest = _base_manifest(
            contracts={"compute.provider": "^1.0.0", "ui.companion_cards": "^1.0.0"},
            contributes={"guideSections": [_valid_guide_section()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertFalse(res["ok"])
        self.assertEqual(_missing_contract_fields(res), {"contracts.ui.guide_extensions"})


class TestWave3OnboardingSteps(unittest.TestCase):
    def test_valid_steps_ready_on_both_runtimes(self) -> None:
        for rk in ("declarative", "subprocess_rpc"):
            manifest = _base_manifest(
                runtime_kind=rk,
                contributes={"onboardingSteps": [_valid_onboarding_step()]},
            )
            res = pc.validate_manifest(manifest)
            self.assertTrue(res["ok"], f"{rk}: {res['errors']}")
            pf = pc.preflight_plugin(manifest)
            self.assertEqual(pf["verdict"], "READY", f"{rk}: {pf['reasons']}")

    def test_minimal_step_is_id_title_description(self) -> None:
        minimal = {"id": "first-bead", "title": "Open a bead", "description": "Claim a ready bead."}
        res = pc.validate_manifest(_base_manifest(contributes={"onboardingSteps": [minimal]}))
        self.assertTrue(res["ok"], res["errors"])

    def test_empty_list_allowed_and_max_limit_enforced(self) -> None:
        self.assertTrue(pc.validate_manifest(_base_manifest(contributes={"onboardingSteps": []}))["ok"])
        too_many = [
            _valid_onboarding_step(id=f"step-{i:02d}")
            for i in range(pc.MAX_ONBOARDING_STEPS_PER_PLUGIN + 1)
        ]
        res = pc.validate_manifest(_base_manifest(contributes={"onboardingSteps": too_many}))
        self.assertIn("TOO_MANY_ONBOARDING_STEPS", _error_codes(res))

    def test_non_list_duplicate_and_bad_id(self) -> None:
        self.assertIn(
            "INVALID_ONBOARDING_STEPS",
            _error_codes(pc.validate_manifest(_base_manifest(contributes={"onboardingSteps": "nope"}))),
        )
        manifest = _base_manifest(
            contributes={
                "onboardingSteps": [
                    42,
                    _valid_onboarding_step(id="Bad Step"),
                    _valid_onboarding_step(id="dup-step"),
                    _valid_onboarding_step(id="dup-step"),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {"INVALID_ONBOARDING_STEP", "INVALID_ONBOARDING_STEP_ID", "DUPLICATE_ONBOARDING_STEP_ID"}.issubset(codes),
            codes,
        )

    def test_title_description_order_and_action_label_bounds(self) -> None:
        manifest = _base_manifest(
            contributes={
                "onboardingSteps": [
                    _valid_onboarding_step(
                        id="bad-fields",
                        title="<b>Bad</b>",
                        description="d" * 321,
                        order=True,
                        actionLabel="a" * 41,
                    ),
                    _valid_onboarding_step(
                        id="bad-bounds",
                        title="x" * 81,
                        description="",
                        order=10001,
                        actionLabel="   ",
                    ),
                    _valid_onboarding_step(id="no-desc", title="No desc"),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {
                "INVALID_ONBOARDING_STEP_TITLE",
                "INVALID_ONBOARDING_STEP_DESCRIPTION",
                "INVALID_ONBOARDING_STEP_ORDER",
                "INVALID_ONBOARDING_STEP_ACTION_LABEL",
            }.issubset(codes),
            codes,
        )

    def test_action_href_rejects_schemes_protocol_relative_and_traversal(self) -> None:
        bad_hrefs = [
            "javascript:alert(1)",
            "data:text/html;base64,AAAA",
            "http://evil.example/x",
            "https://evil.example/x",
            "//evil.example/x",
            "/../x",
            "/a//b",
            "C:\\x",
            "/%2e%2e/x",
            "#",
            ["x"],
            {"h": "/beads"},
        ]
        for href in bad_hrefs:
            res = pc.validate_manifest(
                _base_manifest(
                    contributes={"onboardingSteps": [_valid_onboarding_step(id="href-bad", actionHref=href)]}
                )
            )
            self.assertIn("INVALID_ONBOARDING_STEP_ACTION_HREF", _error_codes(res), f"href={href!r}")

        ok_manifest = _base_manifest(
            contributes={
                "onboardingSteps": [
                    _valid_onboarding_step(id="href-path", actionHref="/beads"),
                    _valid_onboarding_step(id="href-frag", actionHref="#glossary-anchor"),
                    _valid_onboarding_step(id="href-both", actionHref="/beads#ready"),
                ]
            }
        )
        res_ok = pc.validate_manifest(ok_manifest)
        self.assertTrue(res_ok["ok"], res_ok["errors"])

    def test_missing_guide_contract_rejected(self) -> None:
        manifest = _base_manifest(
            contracts={"compute.provider": "^1.0.0", "ui.companion_cards": "^1.0.0"},
            contributes={"onboardingSteps": [_valid_onboarding_step()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertFalse(res["ok"])
        self.assertEqual(_missing_contract_fields(res), {"contracts.ui.guide_extensions"})


class TestWave3TrayItems(unittest.TestCase):
    def test_open_path_item_ok_on_both_runtimes(self) -> None:
        for rk in ("declarative", "subprocess_rpc"):
            manifest = _base_manifest(
                runtime_kind=rk,
                contributes={"trayItems": [_valid_tray_item()]},
            )
            res = pc.validate_manifest(manifest)
            self.assertTrue(res["ok"], f"{rk}: {res['errors']}")
            pf = pc.preflight_plugin(manifest)
            self.assertEqual(pf["verdict"], "READY", f"{rk}: {pf['reasons']}")

    def test_rpc_item_ok_on_subprocess_blocked_on_declarative(self) -> None:
        ok_manifest = _base_manifest(
            runtime_kind="subprocess_rpc",
            contributes={"trayItems": [_valid_rpc_tray_item()]},
        )
        res = pc.validate_manifest(ok_manifest)
        self.assertTrue(res["ok"], res["errors"])

        blocked = _base_manifest(
            runtime_kind="declarative",
            contributes={"trayItems": [_valid_rpc_tray_item()]},
        )
        res_bad = pc.validate_manifest(blocked)
        self.assertFalse(res_bad["ok"])
        fields = {
            e["field"]
            for e in res_bad["errors"]
            if e["code"] == "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED"
        }
        self.assertEqual(fields, {"contributes.trayItems[0].actionKind"})
        pf = pc.preflight_plugin(blocked)
        self.assertEqual(pf["verdict"], "BLOCKED")

    def test_open_path_rules(self) -> None:
        bad_paths = [
            "//evil.example/x",
            "/den//x",
            "/../x",
            "javascript:alert(1)",
            "https://evil.example/x",
            "/den\\..\\x",
            "#frag",
            "",
            ["x"],
        ]
        for path in bad_paths:
            res = pc.validate_manifest(
                _base_manifest(contributes={"trayItems": [_valid_tray_item(id="path-bad", openPath=path)]})
            )
            self.assertIn("INVALID_TRAY_ITEM_OPEN_PATH", _error_codes(res), f"openPath={path!r}")

        item = _valid_tray_item(id="path-missing")
        del item["openPath"]
        res = pc.validate_manifest(_base_manifest(contributes={"trayItems": [item]}))
        self.assertIn("INVALID_TRAY_ITEM_OPEN_PATH", _error_codes(res))

        ok_manifest = _base_manifest(
            contributes={
                "trayItems": [
                    _valid_tray_item(id="ok-1", openPath="/den"),
                    _valid_tray_item(id="ok-2", openPath="/beads/ready"),
                ]
            }
        )
        res_ok = pc.validate_manifest(ok_manifest)
        self.assertTrue(res_ok["ok"], res_ok["errors"])

    def test_rpc_method_rules_and_cross_field_forbidden_keys(self) -> None:
        # _RPC_ACTION_RE caps the method body at 64 chars (first char + {0,63}).
        bad_methods = ["sh:rm -rf /", "rpc:", "http://x/y", ["rpc:x"], "rpc:" + "a" * 65]
        for method in bad_methods:
            res = pc.validate_manifest(
                _base_manifest(contributes={"trayItems": [_valid_rpc_tray_item(id="rpc-bad", rpcMethod=method)]})
            )
            self.assertIn("INVALID_TRAY_ITEM_RPC_METHOD", _error_codes(res), f"rpcMethod={method!r}")

        item = _valid_rpc_tray_item(id="rpc-missing")
        del item["rpcMethod"]
        res = pc.validate_manifest(_base_manifest(contributes={"trayItems": [item]}))
        self.assertIn("INVALID_TRAY_ITEM_RPC_METHOD", _error_codes(res))

        res_cross = pc.validate_manifest(
            _base_manifest(
                contributes={
                    "trayItems": [
                        _valid_tray_item(id="cross-1", rpcMethod="rpc:den.sync"),
                        _valid_rpc_tray_item(id="cross-2", openPath="/den"),
                    ]
                }
            )
        )
        codes = _error_codes(res_cross)
        self.assertIn("INVALID_TRAY_ITEM_FORBIDDEN_RPC_METHOD", codes)
        self.assertIn("INVALID_TRAY_ITEM_FORBIDDEN_OPEN_PATH", codes)

    def test_label_order_kind_and_id_bounds(self) -> None:
        manifest = _base_manifest(
            contributes={
                "trayItems": [
                    _valid_tray_item(id="bad-fields", label="<b>x</b>", actionKind="shell", order=True),
                    _valid_tray_item(id="bad-bounds", label="x" * 49, order=-1),
                    _valid_tray_item(id="Bad_ID", openPath="/x"),
                    _valid_tray_item(id="dup-tray"),
                    _valid_tray_item(id="dup-tray"),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {
                "INVALID_TRAY_ITEM_LABEL",
                "INVALID_TRAY_ITEM_ACTION_KIND",
                "INVALID_TRAY_ITEM_ORDER",
                "INVALID_TRAY_ITEM_ID",
                "DUPLICATE_TRAY_ITEM_ID",
            }.issubset(codes),
            codes,
        )

    def test_empty_list_and_max_limit(self) -> None:
        self.assertTrue(pc.validate_manifest(_base_manifest(contributes={"trayItems": []}))["ok"])
        too_many = [
            _valid_tray_item(id=f"tray-{i:02d}")
            for i in range(pc.MAX_TRAY_ITEMS_PER_PLUGIN + 1)
        ]
        res = pc.validate_manifest(_base_manifest(contributes={"trayItems": too_many}))
        self.assertIn("TOO_MANY_TRAY_ITEMS", _error_codes(res))

    def test_missing_companion_contract_rejected(self) -> None:
        manifest = _base_manifest(
            contracts={"compute.provider": "^1.0.0", "ui.guide_extensions": "^1.0.0"},
            contributes={"trayItems": [_valid_tray_item()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertFalse(res["ok"])
        self.assertEqual(_missing_contract_fields(res), {"contracts.ui.companion_cards"})


class TestWave3MobileCards(unittest.TestCase):
    def test_valid_card_preflight_ready(self) -> None:
        minimal = {"id": "mini-card", "title": "Mini", "entry": "ui/mini.html"}
        manifest = _base_manifest(
            contributes={"mobileCards": [minimal, _valid_mobile_card()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "READY")
        self.assertFalse(pf["blocksUpdate"])

    def test_declarative_runtime_rejected(self) -> None:
        manifest = _base_manifest(
            runtime_kind="declarative",
            contributes={"mobileCards": [_valid_mobile_card()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertFalse(res["ok"])
        fields = {
            e["field"]
            for e in res["errors"]
            if e["code"] == "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED"
        }
        self.assertEqual(fields, {"contributes.mobileCards"})
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "BLOCKED")

    def test_missing_companion_contract_rejected(self) -> None:
        manifest = _base_manifest(
            contracts={"compute.provider": "^1.0.0", "ui.guide_extensions": "^1.0.0"},
            contributes={"mobileCards": [_valid_mobile_card()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertFalse(res["ok"])
        self.assertEqual(_missing_contract_fields(res), {"contracts.ui.companion_cards"})

    def test_entry_html_traversal_scheme_and_extension_rejected(self) -> None:
        bad_entries = [
            "../evil.html",
            "ui/%2e%2e/evil.html",
            "ui/%2f/evil.html",
            "ui/%5cevil.html",
            "https://evil.example/card.html",
            "javascript:alert(1).html",
            "ui\\card.html",
            "/ui/card.html",
            "ui/card.svg",
            "ui/card.js",
            "ui/card.html?x=1",
            "ui/card.html#frag",
            "ui/card.html\x00.png",
            "",
        ]
        for entry in bad_entries:
            res = pc.validate_manifest(
                _base_manifest(contributes={"mobileCards": [_valid_mobile_card(id="ent-bad", entry=entry)]})
            )
            self.assertIn("INVALID_MOBILE_CARD_ENTRY", _error_codes(res), f"entry={entry!r}")

    def test_priority_refresh_slot_and_title_bounds(self) -> None:
        manifest = _base_manifest(
            contributes={
                "mobileCards": [
                    _valid_mobile_card(
                        id="bad-fields",
                        title="<b>Bad</b>",
                        slot="thread.card",
                        priority=True,
                        refreshSec=False,
                    ),
                    _valid_mobile_card(
                        id="bad-bounds",
                        title="x" * 61,
                        priority=1001,
                        refreshSec=3601,
                    ),
                    _valid_mobile_card(
                        id="bad-bool",
                        priority=-1,
                        refreshSec="60",
                    ),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {
                "INVALID_MOBILE_CARD_TITLE",
                "INVALID_MOBILE_CARD_SLOT",
                "INVALID_MOBILE_CARD_PRIORITY",
                "INVALID_MOBILE_CARD_REFRESH_SEC",
            }.issubset(codes),
            codes,
        )

        ok_manifest = _base_manifest(
            contributes={
                "mobileCards": [
                    _valid_mobile_card(id="ok-min", priority=0, refreshSec=0),
                    _valid_mobile_card(id="ok-max", priority=1000, refreshSec=3600),
                ]
            }
        )
        res_ok = pc.validate_manifest(ok_manifest)
        self.assertTrue(res_ok["ok"], res_ok["errors"])

    def test_empty_list_max_limit_and_bad_shapes(self) -> None:
        self.assertTrue(pc.validate_manifest(_base_manifest(contributes={"mobileCards": []}))["ok"])
        too_many = [
            _valid_mobile_card(id=f"card-{i:02d}")
            for i in range(pc.MAX_MOBILE_CARDS_PER_PLUGIN + 1)
        ]
        res = pc.validate_manifest(_base_manifest(contributes={"mobileCards": too_many}))
        self.assertIn("TOO_MANY_MOBILE_CARDS", _error_codes(res))

        self.assertIn(
            "INVALID_MOBILE_CARDS",
            _error_codes(pc.validate_manifest(_base_manifest(contributes={"mobileCards": {}}))),
        )
        manifest = _base_manifest(
            contributes={
                "mobileCards": [
                    "bad",
                    _valid_mobile_card(id="Bad Card"),
                    _valid_mobile_card(id="dup-card"),
                    _valid_mobile_card(id="dup-card"),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {"INVALID_MOBILE_CARD", "INVALID_MOBILE_CARD_ID", "DUPLICATE_MOBILE_CARD_ID"}.issubset(codes),
            codes,
        )


class TestWave3RuntimeBoundariesAndRegressions(unittest.TestCase):
    def test_declarative_allows_guides_steps_and_open_path_trays_only(self) -> None:
        allowed = _base_manifest(
            runtime_kind="declarative",
            contributes={
                "guideSections": [_valid_guide_section()],
                "onboardingSteps": [_valid_onboarding_step()],
                "trayItems": [_valid_tray_item()],
            },
        )
        res_ok = pc.validate_manifest(allowed)
        self.assertTrue(res_ok["ok"], res_ok["errors"])
        pf_ok = pc.preflight_plugin(allowed)
        self.assertEqual(pf_ok["verdict"], "READY")
        self.assertFalse(pf_ok["blocksUpdate"])

        blocked = _base_manifest(
            runtime_kind="declarative",
            contributes={
                "computeProviders": [_valid_compute_provider()],
                "guideSections": [_valid_guide_section()],
                "onboardingSteps": [_valid_onboarding_step()],
                "trayItems": [_valid_tray_item(), _valid_rpc_tray_item()],
                "mobileCards": [_valid_mobile_card()],
            },
        )
        res_bad = pc.validate_manifest(blocked)
        self.assertFalse(res_bad["ok"])
        self.assertTrue(
            all(e["code"] == "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED" for e in res_bad["errors"]),
            res_bad["errors"],
        )
        blocked_fields = {e["field"] for e in res_bad["errors"]}
        self.assertEqual(
            blocked_fields,
            {
                "contributes.computeProviders",
                "contributes.mobileCards",
                "contributes.trayItems[1].actionKind",
            },
        )
        pf_bad = pc.preflight_plugin(blocked)
        self.assertEqual(pf_bad["verdict"], "BLOCKED")

    def test_all_wave3_surfaces_together_ready_on_subprocess_rpc(self) -> None:
        manifest = _base_manifest(
            runtime_kind="subprocess_rpc",
            contributes={
                "computeProviders": [_valid_compute_provider()],
                "guideSections": [_valid_guide_section()],
                "onboardingSteps": [_valid_onboarding_step()],
                "trayItems": [_valid_tray_item(), _valid_rpc_tray_item()],
                "mobileCards": [_valid_mobile_card()],
            },
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "READY")
        self.assertFalse(pf["blocksUpdate"])

    def test_unhashable_enum_and_bool_values_fail_validation_cleanly(self) -> None:
        provider = _valid_compute_provider(
            id=["rtx"],
            transport=["http"],
            baseUrlPolicy={"p": "localhost_only"},
            capabilities={"build": 1},
            maxConcurrency=True,
            healthCheckRpc=["rpc:x"],
        )
        section = _valid_guide_section(
            id=["g"],
            section={"k": "guide"},
            order=True,
            summary=["s"],
            markdown={"md": "# x"},
            entry=["docs/x.md"],
        )
        step = _valid_onboarding_step(
            id=["s"],
            order={"o": 1},
            actionLabel=["x"],
            actionHref={"h": "/beads"},
        )
        tray_open = _valid_tray_item(id=["t"], order=["1"], openPath=["/den"])
        tray_rpc = _valid_rpc_tray_item(id=["tr"], rpcMethod=["rpc:x"])
        card = _valid_mobile_card(
            id=["c"],
            title=["x"],
            entry=["ui/x.html"],
            slot=["mobile.card"],
            priority=True,
            refreshSec={"r": 60},
        )
        manifest = _base_manifest(
            runtime_kind="subprocess_rpc",
            contributes={
                "computeProviders": [provider],
                "guideSections": [section],
                "onboardingSteps": [step],
                "trayItems": [tray_open, tray_rpc],
                "mobileCards": [card],
            },
        )
        res = pc.validate_manifest(manifest)  # must NOT raise TypeError on unhashable payloads
        self.assertFalse(res["ok"])
        codes = _error_codes(res)
        self.assertTrue(
            {
                "INVALID_COMPUTE_PROVIDER_ID",
                "INVALID_COMPUTE_PROVIDER_TRANSPORT",
                "INVALID_COMPUTE_PROVIDER_BASE_URL_POLICY",
                "INVALID_COMPUTE_PROVIDER_CAPABILITIES",
                "INVALID_COMPUTE_PROVIDER_MAX_CONCURRENCY",
                "INVALID_COMPUTE_PROVIDER_HEALTH_CHECK_RPC",
                "INVALID_GUIDE_SECTION_ID",
                "INVALID_GUIDE_SECTION_KIND",
                "INVALID_GUIDE_SECTION_ORDER",
                "INVALID_GUIDE_SECTION_SUMMARY",
                "INVALID_GUIDE_SECTION_MARKDOWN",
                "INVALID_GUIDE_SECTION_ENTRY",
                "INVALID_ONBOARDING_STEP_ID",
                "INVALID_ONBOARDING_STEP_ORDER",
                "INVALID_ONBOARDING_STEP_ACTION_LABEL",
                "INVALID_ONBOARDING_STEP_ACTION_HREF",
                "INVALID_TRAY_ITEM_ID",
                "INVALID_TRAY_ITEM_ORDER",
                "INVALID_TRAY_ITEM_OPEN_PATH",
                "INVALID_TRAY_ITEM_RPC_METHOD",
                "INVALID_MOBILE_CARD_ID",
                "INVALID_MOBILE_CARD_TITLE",
                "INVALID_MOBILE_CARD_ENTRY",
                "INVALID_MOBILE_CARD_SLOT",
                "INVALID_MOBILE_CARD_PRIORITY",
                "INVALID_MOBILE_CARD_REFRESH_SEC",
            }.issubset(codes),
            codes,
        )
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "BLOCKED")

    def test_wave1_and_wave2_surfaces_preserved_and_still_valid(self) -> None:
        reg = pc.load_core_contracts()
        contracts = reg["contracts"]
        for surface, ver in LEGACY_CONTRACT_SURFACES.items():
            self.assertEqual(contracts.get(surface), ver, f"surface {surface}")
        for surface, ver in WAVE3_CONTRACT_SURFACES.items():
            self.assertEqual(contracts.get(surface), ver, f"surface {surface}")

        wave2_manifest = _base_manifest(
            contracts={
                "ui.cockpit_widgets": "^1.0.0",
                "ui.composer_actions": "^1.0.0",
                "ui.personas": "^1.0.0",
            },
            contributes={
                "cockpitWidgets": [
                    {"id": "gpu-vitals", "title": "GPU Vitals", "entry": "ui/gpu-vitals.html"}
                ],
                "composerActions": [
                    {
                        "id": "daily-standup",
                        "label": "Daily Standup",
                        "kind": "prompt_template",
                        "promptTemplate": "Summarize today.",
                    }
                ],
                "personas": [{"id": "amber-fox", "name": "Amber Fox"}],
            },
        )
        res = pc.validate_manifest(wave2_manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(wave2_manifest)
        self.assertEqual(pf["verdict"], "READY")

    def test_existing_repo_plugins_remain_ready(self) -> None:
        for plugin_name in ("local.hue-alerts", "local.wolfepack-dev-theme"):
            manifest_path = REPO_ROOT / "plugins" / plugin_name / "plugin.json"
            val = pc.validate_manifest_file(manifest_path)
            self.assertTrue(val["ok"], f"{plugin_name}: {val['errors']}")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            pf = pc.preflight_plugin(copy.deepcopy(manifest))
            self.assertEqual(pf["verdict"], "READY", f"{plugin_name}: {pf['reasons']}")


if __name__ == "__main__":
    unittest.main()