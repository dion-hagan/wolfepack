"""Hermetic tests for WolfeDen Wave 2 plugin contract expansion (wp-3qi.14):
cockpitWidgets, composerActions, and personas.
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
        "id": "local.wave-two-demo",
        "name": "Wave 2 Demo",
        "version": "1.0.0",
        "origin": "local",
        "trustTier": "sandboxed_rpc",
        "contracts": contracts if contracts is not None else {
            "ui.cockpit_widgets": "^1.0.0",
            "ui.composer_actions": "^1.0.0",
            "ui.personas": "^1.0.0",
        },
        "runtime": runtime,
        "contributes": contributes if contributes is not None else {},
    }


def _valid_cockpit_widget(**overrides) -> dict:
    widget = {
        "id": "gpu-vitals",
        "title": "GPU Vitals",
        "entry": "ui/gpu-vitals.html",
        "slot": "cockpit.widget",
        "mode": "sandboxed-iframe",
        "size": "md",
        "priority": 100,
        "refreshSec": 30,
    }
    widget.update(overrides)
    return widget


def _valid_prompt_action(**overrides) -> dict:
    action = {
        "id": "daily-standup",
        "label": "Daily Standup",
        "description": "Draft a crisp daily status recap.",
        "slashCommand": "/standup-note",
        "placement": "both",
        "kind": "prompt_template",
        "promptTemplate": "Summarize:\n\t- Completed today\n\t- Next up",
    }
    action.update(overrides)
    return action


def _valid_rpc_action(**overrides) -> dict:
    action = {
        "id": "sync-tracker",
        "label": "Sync Tracker",
        "description": "Run tracker sync via plugin RPC.",
        "slashCommand": "/sync-tracker",
        "placement": "palette",
        "kind": "rpc",
        "action": "rpc:tracker.sync",
    }
    action.update(overrides)
    return action


def _valid_persona(**overrides) -> dict:
    persona = {
        "id": "amber-fox",
        "name": "Amber Fox",
        "tagline": "Concise code reviewer focused on edge cases.",
        "traits": ["calm", "thorough", "direct"],
        "accentColor": "#f59e0b",
        "avatarEmoji": "🦊",
        "avatarAsset": "avatars/amber-fox.webp",
        "promptStyle": "Lead with the highest-risk finding in one sentence.",
    }
    persona.update(overrides)
    return persona


def _error_codes(result: dict) -> set[str]:
    return {e["code"] for e in result["errors"]}


class TestWave2CoreContracts(unittest.TestCase):
    def test_additive_surfaces_and_existing_versions_preserved(self) -> None:
        reg = pc.load_core_contracts()
        contracts = reg["contracts"]
        expected = {
            "ui.slots": "1.1.0",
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
        for surface, ver in expected.items():
            self.assertEqual(contracts.get(surface), ver, f"surface {surface}")

    def test_wave2_ui_slots_registered_non_exclusive(self) -> None:
        reg = pc.load_core_contracts()
        expected_spec = {
            "exclusive": False,
            "maxOwners": None,
            "backingModule": "js/plugin-slots.js",
        }
        for slot_name in ("cockpit.widget", "composer.action", "command.palette"):
            pat, spec = pc.match_v1_ui_slot(slot_name, reg)
            self.assertEqual(pat, slot_name)
            self.assertEqual(spec, expected_spec)


class TestWave2CockpitWidgets(unittest.TestCase):
    def test_valid_minimal_and_full_widget_preflight_ready(self) -> None:
        minimal = {"id": "mini-stat", "title": "Mini Stat", "entry": "ui/mini.html"}
        manifest = _base_manifest(
            contributes={"cockpitWidgets": [minimal, _valid_cockpit_widget()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "READY")
        self.assertFalse(pf["blocksUpdate"])

    def test_empty_list_allowed_and_max_limit_enforced(self) -> None:
        res_empty = pc.validate_manifest(_base_manifest(contributes={"cockpitWidgets": []}))
        self.assertTrue(res_empty["ok"], res_empty["errors"])

        too_many = [
            _valid_cockpit_widget(id=f"widget-{i:02d}")
            for i in range(pc.MAX_COCKPIT_WIDGETS_PER_PLUGIN + 1)
        ]
        res_many = pc.validate_manifest(_base_manifest(contributes={"cockpitWidgets": too_many}))
        self.assertFalse(res_many["ok"])
        self.assertIn("TOO_MANY_COCKPIT_WIDGETS", _error_codes(res_many))

    def test_non_list_non_object_duplicate_and_bad_id(self) -> None:
        self.assertIn(
            "INVALID_COCKPIT_WIDGETS",
            _error_codes(pc.validate_manifest(_base_manifest(contributes={"cockpitWidgets": {}}))),
        )
        manifest = _base_manifest(
            contributes={
                "cockpitWidgets": [
                    "bad",
                    _valid_cockpit_widget(id="Bad_ID"),
                    _valid_cockpit_widget(id="dup-id"),
                    _valid_cockpit_widget(id="dup-id"),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {"INVALID_COCKPIT_WIDGET", "INVALID_COCKPIT_WIDGET_ID", "DUPLICATE_COCKPIT_WIDGET_ID"}.issubset(codes),
            codes,
        )

    def test_entry_traversal_scheme_and_extension_rejected(self) -> None:
        bad_entries = [
            "../evil.html",
            "ui/%2e%2e/evil.html",
            "ui/%2f/evil.html",
            "ui/%5cevil.html",
            "https://evil.example/widget.html",
            "javascript:alert(1).html",
            "ui/widget.html?x=1",
            "ui/widget.html#frag",
            "ui/widget.svg",
            "ui/widget.js",
            "ui/widget.html\x00.png",
        ]
        for entry in bad_entries:
            res = pc.validate_manifest(
                _base_manifest(contributes={"cockpitWidgets": [_valid_cockpit_widget(entry=entry)]})
            )
            self.assertIn("INVALID_COCKPIT_WIDGET_ENTRY", _error_codes(res), f"entry={entry!r}")

    def test_title_slot_mode_size_priority_and_refresh_bounds(self) -> None:
        manifest = _base_manifest(
            contributes={
                "cockpitWidgets": [
                    _valid_cockpit_widget(
                        id="bad-fields",
                        title="<b>Nope</b>",
                        slot="thread.card",
                        mode="inline-html",
                        size="xl",
                        priority=True,
                        refreshSec=4,
                    ),
                    _valid_cockpit_widget(
                        id="bad-bounds",
                        title="x" * 65,
                        priority=1001,
                        refreshSec=3601,
                    ),
                    _valid_cockpit_widget(
                        id="bad-bool-refresh",
                        priority=-1,
                        refreshSec=False,
                    ),
                ]
            }
        )
        res = pc.validate_manifest(manifest)
        codes = _error_codes(res)
        self.assertTrue(
            {
                "INVALID_COCKPIT_WIDGET_TITLE",
                "INVALID_COCKPIT_WIDGET_SLOT",
                "INVALID_COCKPIT_WIDGET_MODE",
                "INVALID_COCKPIT_WIDGET_SIZE",
                "INVALID_COCKPIT_WIDGET_PRIORITY",
                "INVALID_COCKPIT_WIDGET_REFRESH_SEC",
            }.issubset(codes),
            codes,
        )


class TestWave2ComposerActions(unittest.TestCase):
    def test_valid_prompt_template_and_rpc_actions(self) -> None:
        minimal_prompt = {
            "id": "quick-sum",
            "label": "Quick Summary",
            "kind": "prompt_template",
            "promptTemplate": "Summarize <input> concisely.",
        }
        manifest = _base_manifest(
            runtime_kind="subprocess_rpc",
            contributes={"composerActions": [minimal_prompt, _valid_prompt_action(), _valid_rpc_action()]},
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "READY")

    def test_empty_list_allowed_and_max_limit_enforced(self) -> None:
        self.assertTrue(pc.validate_manifest(_base_manifest(contributes={"composerActions": []}))["ok"])
        too_many = [
            _valid_prompt_action(id=f"act-{i:02d}", slashCommand=f"/act-{i:02d}")
            for i in range(pc.MAX_COMPOSER_ACTIONS_PER_PLUGIN + 1)
        ]
        res = pc.validate_manifest(_base_manifest(contributes={"composerActions": too_many}))
        self.assertIn("TOO_MANY_COMPOSER_ACTIONS", _error_codes(res))

    def test_reserved_slash_commands_and_duplicates_rejected(self) -> None:
        for cmd in sorted(pc.RESERVED_SLASH_COMMANDS):
            res = pc.validate_manifest(
                _base_manifest(contributes={"composerActions": [_valid_prompt_action(slashCommand=cmd)]})
            )
            self.assertIn("RESERVED_SLASH_COMMAND", _error_codes(res), f"cmd={cmd!r}")

        manifest = _base_manifest(
            contributes={
                "composerActions": [
                    _valid_prompt_action(id="act-one", slashCommand="/my-cmd"),
                    _valid_prompt_action(id="act-two", slashCommand="/my-cmd"),
                    _valid_prompt_action(id="act-one", slashCommand="/BadCmd"),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {
                "DUPLICATE_SLASH_COMMAND",
                "DUPLICATE_COMPOSER_ACTION_ID",
                "INVALID_COMPOSER_ACTION_SLASH_COMMAND",
            }.issubset(codes),
            codes,
        )

    def test_prompt_template_forbids_action_and_disallowed_control_chars(self) -> None:
        manifest = _base_manifest(
            contributes={
                "composerActions": [
                    _valid_prompt_action(id="has-act", action="rpc:nope"),
                    _valid_prompt_action(id="nul-pt", promptTemplate="hello\x00world"),
                    _valid_prompt_action(id="cr-pt", promptTemplate="hello\rworld"),
                    _valid_prompt_action(id="empty-pt", promptTemplate="   \n\t "),
                    _valid_prompt_action(id="long-pt", promptTemplate="x" * 2001),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertIn("INVALID_COMPOSER_ACTION_FORBIDDEN_ACTION", codes)
        self.assertIn("INVALID_COMPOSER_ACTION_PROMPT_TEMPLATE", codes)

    def test_label_description_placement_and_rpc_action_validation(self) -> None:
        manifest = _base_manifest(
            contributes={
                "composerActions": [
                    _valid_rpc_action(
                        id="bad-rpc",
                        label="<script>",
                        description="d" * 141,
                        placement="toolbar",
                        action="sh:rm -rf /",
                    ),
                    _valid_prompt_action(id="bad-kind", kind="eval"),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {
                "INVALID_COMPOSER_ACTION_LABEL",
                "INVALID_COMPOSER_ACTION_DESCRIPTION",
                "INVALID_COMPOSER_ACTION_PLACEMENT",
                "INVALID_COMPOSER_ACTION_RPC",
                "INVALID_COMPOSER_ACTION_KIND",
            }.issubset(codes),
            codes,
        )


class TestWave2Personas(unittest.TestCase):
    def test_valid_persona_allowed_on_declarative_and_subprocess(self) -> None:
        minimal = {"id": "cobalt-owl", "name": "Cobalt Owl"}
        for rk in ("declarative", "subprocess_rpc"):
            manifest = _base_manifest(
                runtime_kind=rk,
                contributes={"personas": [minimal, _valid_persona()]},
            )
            res = pc.validate_manifest(manifest)
            self.assertTrue(res["ok"], f"{rk}: {res['errors']}")
            pf = pc.preflight_plugin(manifest)
            self.assertEqual(pf["verdict"], "READY", f"{rk}: {pf['reasons']}")

    def test_reserved_persona_ids_and_duplicates_rejected(self) -> None:
        for pid in sorted(pc.RESERVED_PERSONA_IDS):
            res = pc.validate_manifest(
                _base_manifest(contributes={"personas": [_valid_persona(id=pid)]})
            )
            self.assertIn("RESERVED_PERSONA_ID", _error_codes(res), f"pid={pid!r}")

        manifest = _base_manifest(
            contributes={
                "personas": [
                    _valid_persona(id="same-persona"),
                    _valid_persona(id="same-persona"),
                    _valid_persona(id="Bad_Persona"),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {"DUPLICATE_PERSONA_ID", "INVALID_PERSONA_ID"}.issubset(codes),
            codes,
        )

    def test_avatar_asset_rejects_svg_traversal_and_schemes(self) -> None:
        for ext in (".png", ".webp", ".jpg", ".jpeg"):
            res = pc.validate_manifest(
                _base_manifest(contributes={"personas": [_valid_persona(avatarAsset=f"avatars/ok{ext}")]})
            )
            self.assertTrue(res["ok"], f"ext={ext}: {res['errors']}")

        bad_assets = [
            "avatars/evil.svg",
            "avatars/EVIL.SVG",
            "avatars/index.html",
            "../outside.png",
            "avatars/%2e%2e/secret.png",
            "avatars/%5csecret.png",
            "https://evil.example/a.png",
            "data:image/png;base64,AAAA",
            "avatars/a.png?v=1",
            "avatars/a.png#x",
            "avatars/a.png\x00.jpg",
        ]
        for asset in bad_assets:
            res = pc.validate_manifest(
                _base_manifest(contributes={"personas": [_valid_persona(avatarAsset=asset)]})
            )
            self.assertIn("INVALID_PERSONA_AVATAR_ASSET", _error_codes(res), f"asset={asset!r}")

    def test_persona_field_bounds_and_max_limit(self) -> None:
        too_many = [
            _valid_persona(id=f"persona-{i:02d}")
            for i in range(pc.MAX_PERSONAS_PER_PLUGIN + 1)
        ]
        self.assertIn(
            "TOO_MANY_PERSONAS",
            _error_codes(pc.validate_manifest(_base_manifest(contributes={"personas": too_many}))),
        )

        manifest = _base_manifest(
            contributes={
                "personas": [
                    _valid_persona(
                        id="bad-fields",
                        name="<b>Bad</b>",
                        tagline="t" * 121,
                        traits=[],
                        accentColor="orange",
                        avatarEmoji="e" * 17,
                        promptStyle="p" * 601,
                    ),
                    _valid_persona(
                        id="bad-traits-count",
                        traits=[f"t{i}" for i in range(9)],
                        accentColor="#12",
                        avatarEmoji="<x>",
                    ),
                ]
            }
        )
        codes = _error_codes(pc.validate_manifest(manifest))
        self.assertTrue(
            {
                "INVALID_PERSONA_NAME",
                "INVALID_PERSONA_TAGLINE",
                "INVALID_PERSONA_TRAITS",
                "INVALID_PERSONA_ACCENT_COLOR",
                "INVALID_PERSONA_AVATAR_EMOJI",
                "INVALID_PERSONA_PROMPT_STYLE",
            }.issubset(codes),
            codes,
        )


class TestWave2RuntimeBoundariesAndRegressions(unittest.TestCase):
    def test_declarative_allows_personas_and_prompt_templates_only(self) -> None:
        allowed = _base_manifest(
            runtime_kind="declarative",
            contributes={
                "personas": [_valid_persona()],
                "composerActions": [_valid_prompt_action()],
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
                "personas": [_valid_persona()],
                "cockpitWidgets": [_valid_cockpit_widget()],
                "composerActions": [_valid_prompt_action(), _valid_rpc_action()],
            },
        )
        res_bad = pc.validate_manifest(blocked)
        self.assertFalse(res_bad["ok"])
        blocked_fields = {
            e["field"] for e in res_bad["errors"] if e["code"] == "DECLARATIVE_CONTRIBUTION_NOT_ALLOWED"
        }
        self.assertEqual(
            blocked_fields,
            {"contributes.cockpitWidgets", "contributes.composerActions[1].kind"},
        )
        pf_bad = pc.preflight_plugin(blocked)
        self.assertEqual(pf_bad["verdict"], "BLOCKED")

    def test_all_wave2_surfaces_together_ready_on_subprocess_rpc(self) -> None:
        manifest = _base_manifest(
            runtime_kind="subprocess_rpc",
            contributes={
                "cockpitWidgets": [_valid_cockpit_widget()],
                "composerActions": [_valid_prompt_action(), _valid_rpc_action()],
                "personas": [_valid_persona()],
            },
        )
        res = pc.validate_manifest(manifest)
        self.assertTrue(res["ok"], res["errors"])
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "READY")
        self.assertFalse(pf["blocksUpdate"])

    def test_unhashable_enum_values_fail_validation_cleanly(self) -> None:
        widget = _valid_cockpit_widget(slot=["cockpit.widget"], mode={"m": "sandboxed-iframe"}, size=["md"])
        act_prompt = _valid_prompt_action(
            id="bad-prompt",
            slashCommand=["/ok"],
            placement={"p": "both"},
        )
        act_kind = _valid_prompt_action(id="bad-kind", slashCommand="/ok-two", kind=["rpc"])
        persona = _valid_persona(id=["amber-fox"], accentColor={"hex": "#fff"})
        manifest = _base_manifest(
            runtime_kind="subprocess_rpc",
            contributes={
                "cockpitWidgets": [widget],
                "composerActions": [act_prompt, act_kind],
                "personas": [persona],
            },
        )
        res = pc.validate_manifest(manifest)
        self.assertFalse(res["ok"])
        codes = _error_codes(res)
        self.assertTrue(
            {
                "INVALID_COCKPIT_WIDGET_SLOT",
                "INVALID_COCKPIT_WIDGET_MODE",
                "INVALID_COCKPIT_WIDGET_SIZE",
                "INVALID_COMPOSER_ACTION_SLASH_COMMAND",
                "INVALID_COMPOSER_ACTION_PLACEMENT",
                "INVALID_COMPOSER_ACTION_KIND",
                "INVALID_PERSONA_ID",
                "INVALID_PERSONA_ACCENT_COLOR",
            }.issubset(codes),
            codes,
        )
        pf = pc.preflight_plugin(manifest)
        self.assertEqual(pf["verdict"], "BLOCKED")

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
